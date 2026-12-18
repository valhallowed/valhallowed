"""vhd apply: bring the install's containers in line with its manifest (G13).

It holds Docker's socket for its run alone, as vhd import and vhd export do, which share its lock
and what it learns of the host. Two rules shape it: restarting a world that may have players online
takes the server manager's confirmation, and .vhd/compose.json names what Compose last ran
successfully, so a failed or interrupted run leaves both the install and the next run's players
check as they were.
"""

import fcntl
import json
import os
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn, TextIO

from vhd_control import client, layout, manifest
from vhd_control.docker import Docker, DockerError
from vhd_control.manifest import Settings
from vhd_control.reconcile import Child, Generation, Service, reconcile
from vhd_control.render import GAME_RUNTIME_IMAGE, IMAGES, LOCKED_DOWN, Host, backups_folder, data_volume, render
from vhd_control.schemas import Schemas
from vhd_control.status import WorldView
from vhd_control.store import Handed, State, Store

# Docker Engine 26, the first with volume subpaths.
MIN_ENGINE_API = (1, 45)
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
VOLUME_LABEL = "com.docker.compose.volume"
# How long Compose waits for the containers it starts to run.
WAIT_TIMEOUT_S = 300
APPLY_LOCK = ".apply.lock"
# Makes each world's backup folder, named in its arguments, and gives it to the game runtime's user.
# A link is refused: the world's bind mount would follow it to wherever it points.
MAKE_BACKUP_FOLDERS = (
    f'set -e; for d; do f="{layout.BACKUPS}/$d"; test ! -L "$f"; mkdir -p "$f"; chown vhd:vhd "$f"; done'
)
IGNORE_ORPHANS = "COMPOSE_IGNORE_ORPHANS"
# Compose's own keys for the limits every container VHD runs keeps, as docker run's flags.
LOCKED_DOWN_FLAGS = tuple(
    f"--{key.replace('_', '-')}={value}" for key, values in LOCKED_DOWN.items() for value in values
)


class Refused(Exception):
    """vhd apply will not go ahead. The message says why, and what to do instead."""


@dataclass(frozen=True)
class _Restart:
    world: str
    # Compose recreates or removes its container.
    container: bool
    # Its runtime gets documents it cannot adopt without restarting the game.
    documents: bool


@dataclass(frozen=True)
class _Before:
    """What the install ran before this apply, to bring back if it fails."""

    generation: Generation | None
    handed: dict[str, Handed[Child]]
    applied: dict[str, int]
    services: dict[str, Handed[Service]]


@dataclass
class Apply:
    install: Path
    generations: Path
    control_dir: Path
    schemas: Schemas
    docker: Docker
    status: Callable[[], dict[str, Any]]
    hostname: str
    out: TextIO
    store: Store = field(init=False)

    def run(self, disconnect_players: bool) -> None:
        settings = manifest.load(self.install, self.schemas)
        self._check_engine()
        host = inspect_host(self.docker, self.hostname, self.install, "apply")
        # vhd runs as root; everything it writes belongs to whom the control plane runs as.
        self.store = Store(self.generations, host.owner)
        with only_run(self.generations):
            self._apply(settings, host, disconnect_players)

    def _apply(self, settings: Settings, host: Host, disconnect_players: bool) -> None:
        self._quiet_orphans(host.owner)
        # Before the players check, not after it: a pull can take minutes.
        pull_missing(self.docker, host.images.values())
        running = self._running(host.project)
        previous = json.loads(self._applied.read_text()) if self._applied.exists() else None
        worlds = self._worlds()
        next_file = self.install / layout.NEXT
        failure: Exception | None = None
        with self.store.locked():
            state = self.store.load()
            before = _Before(state.generation, dict(state.handed), dict(state.applied or {}), dict(state.services))
            # The restores the control plane keeps, or this apply would hand documents without them,
            # which a runtime judging one takes for a drop.
            generation = reconcile(settings, state.generation, restores=state.restores)
            rendered = render(generation, host)
            recreated = _recreated(rendered, previous)
            restarts = _restarts(generation, state, recreated, running, worlds)
            override = self._confirm(restarts, disconnect_players, worlds) if restarts else None
            # After the players check, so a refused apply creates no volume and no folder.
            self._make_map_exports(host, generation)
            self._make_log_folders(host, generation)
            self._make_backup_folders(host, generation)
            confirmed = {cid for cid, restart in restarts.items() if override and restart.world in override}
            self._write(next_file, rendered, host.owner)
            try:
                control_plane = layout.CONTROL_PLANE in recreated and layout.CONTROL_PLANE in running
                self._stop_recreated(host, state, generation, restarts, control_plane)
                moving = self._stage(state, generation, confirmed)
                self._own(host.owner)
            # Whatever failed, worlds may already be stopped or hold new documents.
            except Exception as error:
                failure = error
        if failure is None:
            # Flushed, so it comes before Compose's own output.
            print(
                f"vhd apply: generation {generation.number} for {len(generation.children)} world(s)",
                file=self.out,
                flush=True,
            )
            try:
                self.docker.stream(self._up(host, next_file))
            except Exception as error:
                failure = error
        if failure is not None:
            try:
                self._roll_back(host, before, generation, recreated, failure)
            finally:
                next_file.unlink(missing_ok=True)
        next_file.replace(self._applied)
        with self.store.locked():
            self._commit(self.store.load(), generation, moving, override)

    def _make_map_exports(self, host: Host, generation: Generation) -> None:
        """Make each world's map export directory in its data volume, before Compose mounts it:
        Compose cannot mount a subpath that does not exist. A one-off container of the game
        runtime's image makes it, as that image's own user (its USER, so the uid is written in
        the Dockerfile alone), so that the plugin can write it, and so that a volume new to the
        install still takes the image's /data and its owner on this first mount: Docker copies an
        image's content into an empty named volume only then. The runtime's supervisor makes the
        same directory at each start (runtime/src/vhd_runtime/supervisor.py, Paths.map_export).
        The volume carries Compose's labels, so Compose takes it as its own. Safe to repeat."""
        for cid in sorted(generation.children):
            try:
                volume = self._create_volume(host, data_volume(cid))
                self.docker.output(
                    [
                        "run", "--rm", "--pull", "never", "--network", "none", "--entrypoint", "mkdir",
                        *LOCKED_DOWN_FLAGS,
                        "--volume", f"{volume}:/data",
                        host.images[GAME_RUNTIME_IMAGE], "-p", f"/data/{layout.MAP_EXPORT}",
                    ]
                )  # fmt: skip
            except DockerError as error:
                raise Refused(
                    f"vhd apply could not make the map export directory of world {generation.children[cid].world!r} "
                    f"({error}). Nothing was applied. Check that Docker can run the game runtime image, that the "
                    "volume's /data is owned by the runtime's user, and that /data/map-export, if it exists, is a "
                    "directory; then run vhd apply again."
                ) from error

    def _create_volume(self, host: Host, name: str) -> str:
        """Create the install's volume called name, with Compose's labels so Compose takes it as its
        own, and return its full name. Safe to repeat."""
        volume = f"{host.project}_{name}"
        labels = [f"{PROJECT_LABEL}={host.project}", f"{VOLUME_LABEL}={name}"]
        self.docker.output(["volume", "create", *(f"--label={label}" for label in labels), volume])
        return volume

    def _make_log_folders(self, host: Host, generation: Generation) -> None:
        """Create the install's logs volume and make each child's folder in it, every world's and
        every data-layer service's, before Compose mounts the folder: it cannot mount a subpath
        that does not exist. One one-off container of the game runtime's image makes them all, as
        that image's own user, who owns the volume's root because the image's /logs is the user's
        and a new volume takes it on this first mount, as the data volume takes /data. The data
        layer's images run as the same uid, so each service writes the folder made here for it. A
        folder is readable by anyone, since the control plane runs as the install folder's owner
        and reads it. The run is made even with no world, so the volume's first mount is always
        this image's /logs. Safe to repeat."""
        try:
            volume = self._create_volume(host, layout.LOGS_VOLUME)
            self.docker.output(
                [
                    "run", "--rm", "--pull", "never", "--network", "none", "--entrypoint", "mkdir",
                    *LOCKED_DOWN_FLAGS,
                    "--volume", f"{volume}:{layout.LOGS}",
                    # The root first, so a run with no world still has an operand.
                    host.images[GAME_RUNTIME_IMAGE], "-p", "-m", "755", str(layout.LOGS),
                    *(f"{layout.LOGS}/{name}" for name in sorted([*generation.children, *generation.services])),
                ]
            )  # fmt: skip
        except DockerError as error:
            raise Refused(
                f"vhd apply could not make the log folders ({error}). Nothing was applied. Check that "
                f"Docker can run the game runtime image, that the install's {layout.LOGS_VOLUME} volume's root is "
                "owned by the runtime's user (a volume another container mounted first is not), and that no "
                "folder in it named for a world or a service is a file; then run vhd apply again."
            ) from error

    def _make_backup_folders(self, host: Host, generation: Generation) -> None:
        """Make each world's folder in the backups folder before Compose mounts it."""
        folder = backups_folder(generation.backups, host)
        try:
            make_backup_folders(self.docker, host, folder, generation.children)
        except DockerError as error:
            raise Refused(
                f"vhd apply could not make the worlds' backup folders in {folder} ({error}). Nothing was applied. "
                "Check that Docker can run the game runtime image, and that no world's folder there is a link or "
                "a file; then run vhd apply again."
            ) from error

    def _quiet_orphans(self, owner: tuple[int, int]) -> None:
        """The host's Compose sees the containers vhd apply renders as orphans of compose.yaml,
        and every docker compose run warns, suggesting --remove-orphans, which would delete them.
        The install's .env tells it not to, unless the server manager already set the key."""
        env = self.install / ".env"
        lines = env.read_text().splitlines() if env.exists() else []
        if any(line.split("=", 1)[0].strip() == IGNORE_ORPHANS for line in lines):
            return
        lines.append(f"{IGNORE_ORPHANS}=true")
        temporary = env.with_name(".env.tmp")
        # The file keeps its mode: the server manager may keep it to themselves.
        mode = env.stat().st_mode & 0o777 if env.exists() else 0o644
        temporary.unlink(missing_ok=True)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(descriptor, "w") as file:
            os.fchmod(file.fileno(), mode)
            file.write("\n".join(lines) + "\n")
        os.chown(temporary, *owner)
        temporary.replace(env)

    @property
    def _applied(self) -> Path:
        """The compose file Compose last ran successfully."""
        return self.install / layout.RENDERED

    def _up(self, host: Host, compose_file: Path) -> list[str]:
        return [
            "compose", "-p", host.project, "-f", str(compose_file),
            "up", "--detach", "--wait", "--wait-timeout", str(WAIT_TIMEOUT_S), "--remove-orphans",
        ]  # fmt: skip

    def _roll_back(
        self, host: Host, before: "_Before", generation: Generation, recreated: set[str], error: Exception
    ) -> NoReturn:
        """Something failed once worlds may have been stopped or handed documents: bring the install
        back as it ran. Each world and service gets back the documents it held, since a child from the
        previous release may refuse the new ones, and Compose runs the compose file it last ran
        successfully, which vhd apply has not touched. After a first apply there is no such file:
        the containers this run created are removed instead, since one whose start failed keeps no
        network, and Compose would start it again as it is.
        A control plane Compose recreated and started is stopped before the state is restored, so
        that state is reconciled only by the release that wrote it."""
        ran_before = self._applied.exists()
        rendered = self.install / layout.NEXT
        doing, done = (
            ("bringing back the install as it ran before", "The install is back as it ran before")
            if ran_before
            else ("removing the containers it created", "The containers it created are removed")
        )
        print(f"vhd apply: failed; {doing}", file=self.out, flush=True)
        try:
            if layout.CONTROL_PLANE in recreated and layout.CONTROL_PLANE in self._running(host.project):
                self.docker.stream(["compose", "-p", host.project, "-f", str(rendered), "stop", layout.CONTROL_PLANE])
            with self.store.locked():
                state = self.store.load()
                for cid, handed in before.handed.items():
                    if before.applied.get(cid) == handed.child.port:
                        self.store.publish(cid, handed.child, handed.number)
                for served in before.services.values():
                    self.store.serve(state, served.child, served.number)
                state.generation, state.handed = before.generation, dict(before.handed)
                state.services = dict(before.services)
                self.store.save(state)
                created = set(generation.children) - set(before.handed)
                created |= set(generation.services) - set(before.services)
                self.store.prune(before.applied, created)
            if ran_before:
                self.docker.stream(self._up(host, self._applied))
            else:
                self.docker.stream(["compose", "-p", host.project, "-f", str(rendered), "rm", "--force", "--stop"])
        except DockerError as again:
            raise DockerError(f"{error}; {doing} failed too: {again}") from again
        raise Refused(
            f"vhd apply could not apply generation {generation.number} ({error}). {done}; fix the cause, "
            "then run vhd apply again."
        ) from error

    def _check_engine(self) -> None:
        version = self.docker.output(["version", "--format", "{{.Server.APIVersion}}"]).strip()
        try:
            api = tuple(int(part) for part in version.split("."))
        except ValueError as error:
            raise Refused(f"Docker reported API version {version!r}, which vhd cannot read") from error
        if api < MIN_ENGINE_API:
            raise Refused(f"Docker Engine API {version} is older than VHD needs: install Docker Engine 26 or newer")

    def _running(self, project: str) -> set[str]:
        """The services of this install with a running container."""
        listed = self.docker.output(
            ["ps", "--filter", f"label={PROJECT_LABEL}={project}", "--format", f'{{{{.Label "{SERVICE_LABEL}"}}}}']
        )
        return {line for line in listed.splitlines() if line}

    def _worlds(self) -> dict[str, Any]:
        """What status says of each world, or nothing when the control plane does not answer:
        then no world can be vouched for."""
        try:
            worlds: dict[str, Any] = self.status()["worlds"]
        except client.Unreachable:
            return {}
        return worlds

    def _confirm(
        self, restarts: Mapping[str, _Restart], disconnect_players: bool, worlds: Mapping[str, Any]
    ) -> dict[str, object] | None:
        """Refuse to restart a world that may have players online, unless told to. Told to, it
        returns the override to record with the change: each such world's player count, or None
        where status could not say."""
        occupied: dict[str, int | None] = {}
        for restart in restarts.values():
            entry = worlds.get(restart.world, {})
            view = WorldView(entry.get("state", "unknown"), entry.get("report"), entry.get("report_age_s"))
            if not view.empty:
                players = (view.report or {}).get("players") if view.state != "unknown" else None
                occupied[restart.world] = players
        if not occupied:
            return None
        named = ", ".join(
            f"{world} ({'players unknown' if players is None else f'{players} player(s)'})"
            for world, players in sorted(occupied.items())
        )
        if not disconnect_players:
            raise Refused(
                f"this apply restarts {named}, where players may be online. Wait until status shows "
                "no players, or run: docker compose run --rm vhd apply --disconnect-players"
            )
        print(f"vhd apply: restarting {named}, as asked", file=self.out, flush=True)
        return dict(occupied)

    def _stop_recreated(
        self,
        host: Host,
        state: State,
        generation: Generation,
        restarts: Mapping[str, _Restart],
        control_plane: bool,
    ) -> None:
        """Stop each world whose container and documents both change in place. Handed the
        documents while it ran, its runtime would restart the game on them, and Compose would
        then restart it again. A world moving to a new port reads them only in its new container.
        Stop the control plane too when Compose recreates it: once vhd apply releases the volume's
        lock, the previous release would reconcile over the new generation with its own code, and
        hand on a generation of its own, which the new release's children may refuse."""
        applied = state.applied or {}
        stopping = sorted(
            cid
            for cid, restart in restarts.items()
            if restart.container and restart.documents and applied.get(cid) == generation.children[cid].port
        )
        if control_plane:
            stopping.append(layout.CONTROL_PLANE)
        if stopping:
            self.docker.stream(["compose", "-p", host.project, "-f", str(self._applied), "stop", *stopping])

    def _stage(self, state: State, generation: Generation, confirmed: set[str]) -> set[str]:
        """Hand each runtime what it may read now, and each service its documents, and return the
        worlds moving to a new port.
        Those get their documents in the directory for the new port, which only the container
        Compose creates for it mounts, so the running one never reads a port it does not publish.
        A world whose restart the server manager confirmed gets its documents again, saying so,
        which also frees a runtime waiting for an empty world; any other runtime still waits."""
        for directory in (self.store.root, self.control_dir):
            directory.chmod(0o755)
        applied = state.applied or {}
        moving: set[str] = set()
        for cid, child in generation.children.items():
            handed = state.handed.get(cid)
            if cid in applied and applied[cid] != child.port:
                self.store.publish(cid, child, generation.number, cid in confirmed)
                moving.add(cid)
            elif (
                cid in confirmed
                or handed is None
                or handed.number != generation.number
                or handed.child != child
                # Rewritten when missing too: Compose cannot mount a subpath that is not there.
                or not self.store.holds(cid, child.port)
            ):
                self.store.hand(state, cid, child, generation.number, cid in confirmed)
        # A service faces no players, so it is handed its documents whatever they change.
        for name, service in generation.services.items():
            served = state.services.get(name)
            if served is None or served.number != generation.number or not self.store.serves(name):
                self.store.serve(state, service, generation.number)
        state.generation = generation
        self.store.save(state)
        return moving

    def _commit(
        self, state: State, generation: Generation, moving: set[str], override: dict[str, object] | None
    ) -> None:
        """Once Compose has the containers in line, record what each world now runs, and any
        override of the players check with the generation it applied."""
        if override is not None:
            state.override = {"generation": generation.number, "worlds": override}
        for cid in moving:
            state.handed[cid] = Handed(generation.number, generation.children[cid])
        removed = set(state.handed) - set(generation.children)
        for cid in removed:
            del state.handed[cid]
        state.applied = {cid: child.port for cid, child in generation.children.items()}
        state.services_applied = {name: service.port for name, service in sorted(generation.services.items())}
        state.mounts_applied = {name: service.mounts for name, service in sorted(generation.services.items())}
        state.backups_applied = generation.backups
        state.limits_applied = dict(generation.limits)
        self.store.save(state)
        self.store.prune(state.applied, removed)

    def _own(self, owner: tuple[int, int]) -> None:
        """Give the volumes' roots to the install folder's owner, whom the control plane runs as.
        The store gives it every file and directory it writes."""
        for directory in (self.store.root, self.control_dir):
            os.chown(directory, *owner)

    def _write(self, path: Path, document: dict[str, object], owner: tuple[int, int]) -> None:
        path.parent.mkdir(exist_ok=True)
        os.chown(path.parent, *owner)
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
        os.chown(temporary, *owner)
        temporary.replace(path)


@contextmanager
def only_run(generations: Path) -> Iterator[None]:
    """Hold vhd apply's own lock for the whole run, so no two of vhd apply, vhd import and vhd export
    interleave. Unlike the volume's lock it is not waited for: a second is refused at once."""
    with (generations / APPLY_LOCK).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Refused(
                "another vhd apply, vhd import or vhd export is running on this install; wait for it to finish"
            ) from error
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def inspect_host(docker: Docker, hostname: str, install: Path, command: str) -> Host:
    """What Docker says of the install vhd runs in: its project, the install folder's host path and
    owner, and the release's images. Refuses a vhd not run through Compose from the install folder."""
    container = json.loads(docker.output(["inspect", hostname]))[0]
    mounts = {m["Destination"]: m["Source"] for m in container["Mounts"]}
    project = container["Config"]["Labels"].get(PROJECT_LABEL)
    if str(layout.INSTALL) not in mounts or layout.DOCKER_SOCKET not in mounts or project is None:
        raise Refused(f"run vhd from the install folder, as: docker compose run --rm vhd {command}")
    if ":" in mounts[str(layout.INSTALL)]:
        # --volume reserves the colon, and the backups folder is mounted with it (make_backup_folders).
        raise Refused(
            "the install folder's path holds a ':', which Docker cannot mount; move the install to a path without one"
        )
    config = json.loads(docker.output(["compose", "-f", str(install / "compose.yaml"), "config", "--format", "json"]))
    images = dict(config.get("x-vhd", {}).get("images", {}))
    missing = [name for name in IMAGES if name not in images]
    if missing:
        raise Refused(f"the install's compose.yaml lists no {missing[0]} image; download it again from the release")
    owner = install.stat()
    return Host(project=project, install=mounts[str(layout.INSTALL)], owner=(owner.st_uid, owner.st_gid), images=images)


def pull_missing(docker: Docker, images: Iterable[str]) -> None:
    """Each image, pulled when the host lacks it."""
    for image in sorted(set(images)):
        try:
            docker.output(["image", "inspect", "--format", "{{.Id}}", image])
        except DockerError:
            docker.stream(["pull", image])


def make_backup_folders(docker: Docker, host: Host, folder: str, child_ids: Iterable[str]) -> None:
    """Make each world's folder in the backups folder on the host, owned by the game runtime's user,
    before Docker mounts it: Docker makes a missing bind source as root, where the runtime could not
    write. One one-off container of the game runtime's image makes them all, as root with only the
    capabilities that takes, and gives each to the image's own user by name, so the uid is written
    in the Dockerfile alone. Docker makes the backups folder itself when it is missing, which is why
    this mount is --volume, not the --mount that refuses a missing source; the manifest schema keeps
    the colon --volume reserves out of the manifest's part of the folder's path, and inspect_host out
    of the install folder's. Safe to repeat. Raises DockerError."""
    docker.output(
        [
            "run", "--rm", "--pull", "never", "--network", "none", "--user", "0", "--entrypoint", "sh",
            "--cap-drop=ALL", "--cap-add=CHOWN", "--cap-add=DAC_OVERRIDE",
            "--security-opt=no-new-privileges:true",
            "--volume", f"{folder}:{layout.BACKUPS}",
            host.images[GAME_RUNTIME_IMAGE], "-c", MAKE_BACKUP_FOLDERS, "sh", *sorted(child_ids),
        ]
    )  # fmt: skip


def _recreated(rendered: dict[str, Any], previous: dict[str, Any] | None) -> set[str]:
    """The services whose definition changes, which Compose recreates."""
    before = (previous or {}).get("services", {})
    return {name for name, service in rendered["services"].items() if before.get(name) != service}


def _restarts(
    generation: Generation, state: State, recreated: set[str], running: set[str], worlds: Mapping[str, Any]
) -> dict[str, _Restart]:
    """The running worlds this apply restarts, by child id: those whose container changes, whose
    documents change in a way the runtime cannot adopt in place, whose runtime still waits on
    documents it was handed, whose generation carries a restore its runtime has not acted on, or
    which the manifest no longer has. A restore counts whether handed or not, so --disconnect-players
    confirms it, and a world whose container Compose also recreates is stopped first
    (_stop_recreated); a restore alone stops nothing here, since its runtime restarts the game."""
    restarts: dict[str, _Restart] = {}
    for cid, child in generation.children.items():
        if cid not in running:
            continue
        handed = state.handed.get(cid)
        container = cid in recreated
        report = worlds.get(child.world, {}).get("report", {})
        runs = report.get("generation")
        # Still waiting on what it was handed, though the manifest changed since in what the runtime
        # adopts in place.
        waiting = handed is not None and runs is not None and runs < handed.number and not handed.child.restarts(child)
        asked = child.generation.get("restore")
        restoring = isinstance(asked, dict) and asked.get("id") != report.get("restore", {}).get("id")
        documents = handed is None or handed.child.restarts(child) or waiting or restoring
        if container or documents:
            restarts[cid] = _Restart(child.world, container, documents)
    for cid, handed in state.handed.items():
        if cid in running and cid not in generation.children:
            restarts[cid] = _Restart(handed.child.world, container=True, documents=False)
    return restarts
