"""Reconcile: the settings, and the generation before, into the generation each child runs (B1).

One number counts generations for the whole install. It moves only when some child's
documents change, and a runtime adopts a new number for unchanged documents without a
restart, so a change to one world never restarts another.

The data layer's internal passwords are generated here, never asked for (Secrets), and each
generation carries on the one before's, so a password changes only when the install's state is
lost, and a role new to the install gets one. The database sets every role's password again
whenever they change.
"""

import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from itertools import pairwise
from pathlib import PurePosixPath
from typing import cast

from vhd_control import layout
from vhd_control.manifest import Backups, Commands, InvalidSettings, Limits, Settings, Updates, World
from vhd_control.naming import child_id

STATUS_URL = f"http://{layout.CONTROL_PLANE}:{layout.STATUS_PORT}/status"
# Where each world's plugin posts telemetry (B2).
INTAKE_URL = f"http://{layout.INTAKE}:{layout.INTAKE_PORT}/events"
# Where each world's plugin asks for its commands and reports their outcomes (B3).
BROKER_URL = f"http://{layout.BROKER}:{layout.BROKER_PORT}/"
STATUS_INTERVAL_S = 5
# A world reserves its port through port+2 (Game facts).
WORLD_PORTS = 3
# The database roles the services sign in as, each with a generated password.
ROLES = (layout.INTAKE_ROLE, layout.WEB_MAP_ROLE, layout.BROKER_ROLE)
# What a runtime adopts in place from a newer generation (B1): a change to these alone restarts no
# game, so it never waits for an empty world.
LIVE = ("backups", "updates")
# What the runtime alone decides the cost of: a restore restarts the game once, for an id it has not
# done, and the runtime makes it wait for an empty world; a done one restarts nothing, and one dropped
# before world truth judges it swaps back at a restart the runtime gates like any other. So the
# control plane hands it at once, even while another change to its world waits (Child.early), and its
# runtime keeps the backup it names from pruning.
RUNTIME_GATED = ("restore",)

Token = Callable[[], str]


def _token() -> str:
    """A new password: 32 characters of URL-safe base64."""
    return secrets.token_urlsafe(24)


def last_port(port: int) -> int:
    """The last of the ports a world on port reserves."""
    return port + WORLD_PORTS - 1


@dataclass(frozen=True)
class Child:
    """What reconcile hands one child, a game runtime: its documents, without the generation
    number they are published under."""

    world: str
    port: int
    generation: Mapping[str, object]
    # Never in a repr, so no log line or test diff can carry a password.
    secrets: Mapping[str, object] = field(repr=False)

    def numbered(self, number: int, disconnect_players: bool = False) -> tuple[dict[str, object], dict[str, object]]:
        """The generation and secrets documents as the runtime reads them. disconnect_players
        carries the server manager's confirmation for this generation alone, so it is no part of
        the child: it never makes documents differ, and never restarts a world by itself."""
        generation = {**self.generation, "generation": number}
        if disconnect_players:
            generation["disconnect_players"] = True
        return generation, {**self.secrets, "generation": number}

    def early(self, newer: "Child") -> "Child":
        """The early document for a world whose newer documents wait: these, the last handed, with
        newer's backups, updates and restore, which the runtime takes in place or gates itself."""
        taken = (*LIVE, *RUNTIME_GATED)
        generation = {key: value for key, value in self.generation.items() if key not in taken}
        generation.update({key: value for key, value in newer.generation.items() if key in taken})
        return Child(world=self.world, port=self.port, generation=generation, secrets=self.secrets)

    def restarts(self, other: "Child") -> bool:
        """Whether a runtime running on these documents restarts its game for other's: any change
        but to what it adopts in place, or to a restore, which it gates itself."""
        return _restarting(self) != _restarting(other)


@dataclass(frozen=True)
class Service:
    """What reconcile hands one data-layer service: its documents, without the generation number
    they are published under."""

    name: str
    generation: Mapping[str, object]
    # Never in a repr, so no log line or test diff can carry a password.
    secrets: Mapping[str, object] = field(repr=False)
    # The host port vhd apply publishes for the service, which no document carries: a change to it
    # waits for vhd apply (G13). None for a service the host never reaches.
    port: int | None = None
    # The child ids whose data volumes the service's container mounts, which a change to waits for
    # vhd apply, since only a new container mounts them.
    mounts: tuple[str, ...] = ()

    def numbered(self, number: int) -> tuple[dict[str, object], dict[str, object]]:
        """The generation and secrets documents as the service reads them."""
        return {**self.generation, "generation": number}, {**self.secrets, "generation": number}


@dataclass(frozen=True)
class Restore:
    """A restore the server manager asked for: an opaque id, never reused, and the backup."""

    id: str
    backup: str


@dataclass(frozen=True)
class Generation:
    number: int
    children: Mapping[str, Child]
    services: Mapping[str, Service] = field(default_factory=dict)
    # The host folder of every world's backups, as the manifest names it, which no document carries:
    # each world's container mounts its own folder in it, so a change waits for vhd apply. Empty in
    # a state.json from a release before backups, which the next pass replaces.
    backups: str = ""
    # Each world's resource limits, by child id, which no document carries: its container is created
    # with them, so a change waits for vhd apply. Empty in a state.json from a release before limits,
    # which the next pass replaces.
    limits: Mapping[str, Limits] = field(default_factory=dict)

    def renumbered(self) -> "Generation":
        """The next number for the same documents, which a runtime holding them adopts in place: how
        a world's waiting change takes a number above the one its early document was handed under."""
        return replace(self, number=self.number + 1)


def reconcile(
    settings: Settings,
    previous: Generation | None,
    token: Token = _token,
    restores: Mapping[str, Restore] | None = None,
) -> Generation:
    """The generation for settings, each world's with the restore kept for it, by child id: previous
    itself when no child's documents changed."""
    restores = restores or {}
    _check_ports(settings.worlds)
    children: dict[str, Child] = {}
    for world in settings.worlds:
        cid = child_id(world.name)
        if cid in children:
            raise InvalidSettings(
                f"worlds {children[cid].world!r} and {world.name!r} would share the service name {cid}; rename one"
            )
        children[cid] = _child(world, settings.backups, settings.updates, restores.get(cid))
    services = _services(children, _passwords(previous, token), settings.web_map_port, settings.commands)
    backups = settings.backups.path
    limits = {child_id(world.name): world.limits for world in settings.worlds}
    if (
        previous is not None
        and dict(previous.children) == children
        and dict(previous.services) == services
        and previous.backups == backups
        and dict(previous.limits) == limits
    ):
        return previous
    return Generation(
        number=1 if previous is None else previous.number + 1,
        children=children,
        services=services,
        backups=backups,
        limits=limits,
    )


def web_map_export(child_id: str) -> PurePosixPath:
    """Where the web map mounts a world's map export, read-only."""
    return layout.WEB_MAP_EXPORTS / child_id


def _child(world: World, backups: Backups, updates: Updates, restore: Restore | None) -> Child:
    secrets: dict[str, object] = {"contract": 1}
    if world.password is not None:
        secrets["password"] = world.password
    generation: dict[str, object] = {
        "contract": 5,
        "world": {"name": world.name, "port": world.port},
        "plugin": {"status_interval_s": STATUS_INTERVAL_S, "intake_url": INTAKE_URL, "broker_url": BROKER_URL},
        "backups": {"every_s": backups.every_s, "keep": backups.keep, "keep_daily": backups.keep_daily},
        "updates": {"policy": updates.policy, "every_s": updates.every_s},
        "status_url": STATUS_URL,
    }
    if restore is not None:
        generation["restore"] = {"id": restore.id, "backup": restore.backup}
    return Child(world=world.name, port=world.port, generation=generation, secrets=secrets)


def _restarting(child: Child) -> tuple[str, int, dict[str, object], Mapping[str, object]]:
    """What of a child restarts the game wherever it changes: neither what a runtime adopts in place
    nor what it gates itself."""
    generation = {key: value for key, value in child.generation.items() if key not in (*LIVE, *RUNTIME_GATED)}
    return child.world, child.port, generation, child.secrets


def _passwords(previous: Generation | None, token: Token) -> dict[str, str]:
    """Each role's password: the one the generation before held, or a new one."""
    database = None if previous is None else previous.services.get(layout.DATABASE)
    held = cast(Mapping[str, str], database.secrets["passwords"]) if database is not None else {}
    return {role: held.get(role) or token() for role in ROLES}


def _services(
    children: Mapping[str, Child], passwords: Mapping[str, str], web_map_port: int, commands: Commands
) -> dict[str, Service]:
    """The data layer's documents. Intake takes telemetry from the worlds the generation runs, and
    the broker hands them commands, each world known by its Compose service name, so a world the
    manifest dropped is refused from now on."""
    worlds = {cid: child.world for cid, child in sorted(children.items())}
    reporting = {"status_url": STATUS_URL, "status_interval_s": STATUS_INTERVAL_S}
    return {
        layout.DATABASE: Service(
            name=layout.DATABASE,
            generation={"contract": 1, **reporting},
            secrets={"contract": 3, "passwords": dict(passwords)},
        ),
        layout.INTAKE: Service(
            name=layout.INTAKE,
            generation={
                "contract": 1,
                **reporting,
                "database": _database(layout.INTAKE_ROLE),
                "worlds": worlds,
            },
            secrets={"contract": 1, "password": passwords[layout.INTAKE_ROLE]},
        ),
        layout.WEB_MAP: Service(
            name=layout.WEB_MAP,
            generation={
                "contract": 3,
                **reporting,
                "database": _database(layout.WEB_MAP_ROLE),
                "worlds": [
                    {"name": child.world, "map_export": str(web_map_export(cid))}
                    for cid, child in sorted(children.items())
                ],
            },
            secrets={"contract": 2, "password": passwords[layout.WEB_MAP_ROLE]},
            port=web_map_port,
            mounts=tuple(sorted(children)),
        ),
        layout.BROKER: Service(
            name=layout.BROKER,
            generation={
                "contract": 1,
                **reporting,
                "database": _database(layout.BROKER_ROLE),
                "worlds": worlds,
                "commands": {
                    "enabled": commands.enabled,
                    "world_per_minute": commands.world_per_minute,
                    "player_per_minute": commands.player_per_minute,
                    "expire_after_s": commands.expire_after_s,
                    "verbs": {"teleport": commands.teleport},
                },
            },
            secrets={"contract": 1, "password": passwords[layout.BROKER_ROLE]},
        ),
    }


def _database(role: str) -> dict[str, object]:
    """Where a service signs in to the database, as role: one address for every service."""
    return {"host": layout.DATABASE, "port": layout.DATABASE_PORT, "name": layout.DATABASE_NAME, "user": role}


def _check_ports(worlds: tuple[World, ...]) -> None:
    """What the manifest schema cannot express: no two worlds' port ranges overlap."""
    for lower, upper in pairwise(sorted(worlds, key=lambda w: w.port)):
        last = last_port(lower.port)
        if upper.port <= last:
            raise InvalidSettings(
                f"worlds {lower.name!r} and {upper.name!r} share ports: a world reserves its port through "
                f"port+{WORLD_PORTS - 1}, so {lower.name!r} on {lower.port} reaches {last}"
            )
