"""vhd, the control plane's CLI. It runs from the control plane's image, so a host needs only Docker."""

import argparse
import logging
import os
import signal
import sys
import threading
from datetime import UTC, datetime
from typing import Any, TextIO

from vhd_control import client, filelog, layout, manifest
from vhd_control.apply import Apply, Refused
from vhd_control.daemon import Daemon
from vhd_control.docker import Cli, DockerError
from vhd_control.listeners import control_server, status_server
from vhd_control.manifest import InvalidSettings, duration
from vhd_control.reconcile import last_port, reconcile
from vhd_control.schemas import Schemas
from vhd_control.status import StatusBook
from vhd_control.store import Store
from vhd_control.text import printable
from vhd_control.transfer import Refused as TransferRefused
from vhd_control.transfer import Transfer

# vhd logs: the names that are not a world's, and how many lines by default.
SERVICES = layout.SERVICES
CONTROL_PLANE = layout.CONTROL_PLANE
LOG_LINES = 100


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vhd", description="Valhallowed's control plane CLI.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate", help="check manifest.toml and secrets.toml, and show what they reconcile to")
    commands.add_parser("status", help="show each world and service as the control plane reports it")
    backups = commands.add_parser("backups", help="list a world's backups, newest first")
    backups.add_argument("world", help="the world's save name")
    restore = commands.add_parser("restore", help="restore one of a world's backups, once no players are online")
    restore.add_argument("world", help="the world's save name")
    restore.add_argument("backup", help="the backup's name, as vhd backups lists it")
    logged = commands.add_parser(
        "logs", help="print the newest lines of a world's, a service's or the control plane's log"
    )
    logged.add_argument(
        "name", help=f"a world's save name, a service's name ({', '.join(SERVICES)}), or {CONTROL_PLANE}"
    )
    logged.add_argument(
        "--lines", type=int, default=LOG_LINES, help=f"how many lines, 1 to 1000; {LOG_LINES} by default"
    )
    logged.add_argument("--world", action="store_true", help="name a world, even one named as a service is")
    imported = commands.add_parser(
        "import", help="keep a 1.0+ save from the install folder as a backup of a world, and restore it"
    )
    imported.add_argument("world", help="the world's save name")
    imported.add_argument(
        "path", help="the folder, relative to the install folder, that holds only the save folder, named for the world"
    )
    exported = commands.add_parser(
        "export", help="copy one of a world's backups into the install folder, in the layout the game reads"
    )
    exported.add_argument("world", help="the world's save name")
    exported.add_argument("backup", nargs="?", help="the backup's name, as vhd backups lists it; the newest by default")
    apply = commands.add_parser("apply", help="bring the install's containers in line with its manifest")
    apply.add_argument(
        "--disconnect-players", action="store_true", help="apply even where it restarts a world players may be in"
    )
    commands.add_parser("daemon", help="run the control plane; Compose starts it")
    return parser


def main(argv: list[str] | None = None, out: TextIO = sys.stdout) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format=filelog.LOG_FORMAT, stream=sys.stderr)
    if args.command == "daemon":
        filelog.attach(layout.CONTROL_LOG_FILE, logging.getLogger())
    schemas = Schemas(layout.SCHEMAS)
    try:
        if args.command == "validate":
            validate(schemas, out)
        elif args.command in ("status", "backups", "logs", "restore"):
            _ask(args, schemas, out)
        elif args.command == "apply":
            Apply(
                install=layout.INSTALL,
                generations=layout.GENERATIONS,
                control_dir=layout.CONTROL_DIR,
                schemas=schemas,
                docker=Cli(),
                status=lambda: client.status(layout.CONTROL_SOCKET, schemas),
                hostname=os.environ.get("HOSTNAME", ""),
                out=out,
            ).run(args.disconnect_players)
        elif args.command in ("import", "export"):
            transfer = Transfer(
                install=layout.INSTALL,
                generations=layout.GENERATIONS,
                schemas=schemas,
                docker=Cli(),
                hostname=os.environ.get("HOSTNAME", ""),
                out=out,
            )
            if args.command == "import":
                transfer.import_save(args.world, args.path)
            else:
                transfer.export_backup(args.world, args.backup)
        else:
            daemon(schemas)
    except (InvalidSettings, Refused, DockerError, client.Unreachable, client.Refused, NoSuchWorld) as error:
        print(f"vhd {args.command}: {error}", file=sys.stderr)
        return 1
    except TransferRefused as error:
        # The game runtime image's reason is a container's words: printable text alone reaches a terminal.
        print(f"vhd {args.command}: {printable(str(error))}", file=sys.stderr)
        return 1
    return 0


def _ask(args: argparse.Namespace, schemas: Schemas, out: TextIO) -> None:
    """A command the control API answers."""
    if args.command == "status":
        show_status(client.status(layout.CONTROL_SOCKET, schemas), out)
    elif args.command == "backups":
        show_backups(client.status(layout.CONTROL_SOCKET, schemas), args.world, out)
    elif args.command == "logs":
        for line in client.logs(layout.CONTROL_SOCKET, schemas, log_of(args.name, args.world), args.lines):
            print(line, file=out)
    else:
        kept = client.restore(layout.CONTROL_SOCKET, schemas, args.world, args.backup)
        print(
            f"vhd restore: restore {kept['id']} of {kept['world']}'s backup {kept['backup']} is asked for. "
            "The world's runtime restores it once no players are online, or now with vhd apply "
            "--disconnect-players; vhd status shows while it waits, and how it ends.",
            file=out,
        )


def log_of(name: str, world: bool) -> dict[str, str | bool]:
    """Whose log vhd logs names, as the control API's request names it (contracts/control.logs.schema.json)."""
    if world:
        return {"world": name}
    if name == CONTROL_PLANE:
        return {"control_plane": True}
    if name in SERVICES:
        return {"service": name}
    return {"world": name}


class NoSuchWorld(Exception):
    """vhd names a world the control plane's status does not have."""


def show_backups(status: dict[str, Any], world: str, out: TextIO, now: datetime | None = None) -> None:
    """A world's backups, newest first, each with its age, as its runtime last reported them."""
    now = now or datetime.now(UTC)
    if world not in status["worlds"]:
        raise NoSuchWorld(f"the install runs no world {world}")
    if status["worlds"][world].get("removed"):
        print(f"{world}: removed from the manifest, so vhd restore cannot restore these", file=out)
    backups = status["worlds"][world].get("report", {}).get("backups")
    if backups is None:
        print(f"{world}: its runtime has not reported its backups yet", file=out)
        return
    for name in backups["names"]:
        age = _age_of(name, now)
        print(printable(name) if age is None else f"{printable(name)}, {age} old", file=out)
    if not backups["names"]:
        print(f"{world}: no backup yet", file=out)
    if "failure" in backups:
        print(f"{world}: backups: {printable(backups['failure'])}", file=out)


def validate(schemas: Schemas, out: TextIO) -> None:
    settings = manifest.load(layout.INSTALL, schemas)
    reconcile(settings, None)
    for world in settings.worlds:
        password = "set" if world.password is not None else "unset"
        print(f"world {world.name}: udp {world.port}-{last_port(world.port)}, password {password}", file=out)
    print(f"web map: tcp {settings.web_map_port}", file=out)
    backups = settings.backups
    where = backups.path if backups.path.startswith("/") else f"{backups.path}/, relative to the install folder"
    print(
        f"backups: into {where}, after a new save at most every {duration(backups.every_s)}, "
        f"keeping the newest {backups.keep} and {backups.keep_daily} daily",
        file=out,
    )
    updates = settings.updates
    print(f"updates: {updates.policy}, checking every {duration(updates.every_s)}", file=out)


def show_status(status: dict[str, Any], out: TextIO, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    print(f"generation {status['generation']}", file=out)
    if "refused" in status:
        print(f"refused: {status['refused']}; generation {status['generation']} keeps running", file=out)
    if "override" in status:
        override = status["override"]
        named = ", ".join(
            f"{world} ({'players unknown' if players is None else f'{players} player(s)'})"
            for world, players in sorted(override["worlds"].items())
        )
        print(f"generation {override['generation']} restarted {named}, as the server manager confirmed", file=out)
    for shortfall in status.get("shortfalls", []):
        print(_shortfall(shortfall), file=out)
    for name, world in sorted(status["worlds"].items()):
        print(_world(name, world, now), file=out)
    for name, service in sorted(status["services"].items()):
        line = f"{name} service: {service['state']}"
        report = service.get("report", {})
        if "accepted" in report:
            line += f", {report['accepted']} event(s) taken, {report['dropped']} dropped"
        if "issued" in report:
            line += (
                f", {report['issued']} command(s) issued, {report['ran']} ran, {report['refused']} refused, "
                f"{report['expired']} expired"
            )
        if "reason" in report:
            line += f" ({printable(report['reason'])})"
        if "pending" in service:
            line += f"; generation {service['pending']['generation']} waits for {service['pending']['waits_for']}"
        print(line, file=out)


def _shortfall(shortfall: dict[str, Any]) -> str:
    """A shortfall of the host as a warning: what the install asks, what the host has, and what it
    means. Every world keeps running."""
    asked, has = shortfall["asked"], shortfall["has"]
    if shortfall["kind"] == "memory":
        return (
            f"warning: the worlds' memory limits add up to {_size(asked)}, more than the host's {_size(has)}; "
            "a world may be killed for memory under load"
        )
    if shortfall["kind"] == "cpus":
        return (
            f"warning: the worlds' CPU limits add up to {asked}, more than the host's {has}; "
            "worlds may contend for CPU under load"
        )
    world = shortfall["world"]
    if shortfall["holds"] == "backups":
        return (
            f"warning: {world}'s backups folder has {_size(has)} free, under the {_size(asked)} its runtime keeps "
            "free to take a backup, so it takes none"
        )
    return (
        f"warning: {world}'s data volume has {_size(has)} free, under the {_size(asked)} a restore keeps free; "
        "a restore of it is refused"
    )


def _size(size: int) -> str:
    """A size in bytes, in GiB from one GiB up, else in MiB, rounded down: a host just short of what
    is asked never prints as much as it."""
    if size >= 2**30:
        return f"{size * 100 // 2**30 / 100:.2f}".rstrip("0").rstrip(".") + " GiB"
    return f"{size // 2**20} MiB"


def _world(name: str, world: dict[str, Any], now: datetime) -> str:
    """A world's status line."""
    line = f"{name}: {world['state']}"
    report = world.get("report", {})
    if "players" in report:
        line += f", {report['players']} player(s)"
    if "game_build" in report:
        line += f", game build {report['game_build']}"
    if "reason" in report:
        # A runtime faces players; its words reach a terminal only as printable text.
        line += f" ({printable(report['reason'])})"
    if "backups" in report:
        line += _backups(report["backups"], now)
    line += _restore(world.get("restore"), report.get("restore"))
    line += _update(report.get("update", {}))
    if world.get("removed"):
        line += "; removed from the manifest, waits for vhd apply"
    elif "pending" in world:
        line += f"; generation {world['pending']['generation']} waits for {world['pending']['waits_for']}"
    return line


def _backups(backups: dict[str, Any], now: datetime) -> str:
    """A world's backups for its status line: how many, the newest one's age from its name, and why
    its runtime could not take or keep one."""
    names: list[str] = backups["names"]
    text = ", no backup yet"
    if names:
        text = f", {len(names)} backup(s)"
        age = _age_of(names[0], now)
        if age is not None:
            text += f", the newest {age} old"
    if "failure" in backups:
        text += f" (backups: {printable(backups['failure'])})"
    return text


def _restore(kept: dict[str, str] | None, acted: dict[str, str] | None) -> str:
    """A world's restore for its status line: the one the control plane keeps, and how the runtime
    says the newest one it acted on stands, when that is the one kept, or when none is."""
    text = ""
    if kept is not None:
        text = f"; restore of backup {kept['backup']} asked"
    if acted is not None and (kept is None or acted["id"] == kept["id"]):
        outcome = "under way" if acted["outcome"] == "restoring" else acted["outcome"]
        text += f"; restore {outcome}"
        if "reason" in acted:
            text += f" ({printable(acted['reason'])})"
    return text


def _update(update: dict[str, str]) -> str:
    """What a world's runtime found checking Steam's public game build, for its status line: a build
    that waits, and why the newest check failed or the world has not restarted for it."""
    text = ""
    if "build" in update:
        text += f"; game build {update['build']} waits for an empty world or the next start, as the update policy says"
    if "failure" in update:
        text += f"; game update: {printable(update['failure'])}"
    return text


def _age_of(name: str, now: datetime) -> str | None:
    """The age of a backup named for when it was taken, or None for a name that is no time: a
    runtime's report is a child's words."""
    try:
        taken = datetime.strptime(name, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None
    return _age((now - taken).total_seconds())


def _age(seconds: float) -> str:
    """An age in the largest unit that leaves a number of at least two."""
    whole = max(0, int(seconds))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if whole >= 2 * size:
            return f"{whole // size}{unit}"
    return f"{whole}s"


def daemon(schemas: Schemas) -> None:
    book = StatusBook()
    control = Daemon(install=layout.INSTALL, store=Store(layout.GENERATIONS), schemas=schemas, book=book)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda signum, frame: stop.set())
    signal.signal(signal.SIGINT, lambda signum, frame: stop.set())
    servers = [
        status_server(book, schemas, control.worlds, ("", layout.STATUS_PORT)),
        control_server(control, layout.CONTROL_SOCKET),
    ]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    control.run(stop)
    for server in servers:
        server.shutdown()
        server.server_close()
