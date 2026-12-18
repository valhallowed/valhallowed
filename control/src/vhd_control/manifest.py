"""Ingress (I0): the manifest and the secrets file, read and checked against schema/ (G6, G18).

Nothing past this module reads either file: it hands on Settings, with every default
taken from the manifest schema.
"""

import posixpath
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from vhd_control.schemas import Schemas

MANIFEST_TOML = "manifest.toml"
SECRETS_TOML = "secrets.toml"
MANIFEST_SCHEMA = "schema/manifest.schema.json"
SECRETS_SCHEMA = "schema/secrets.schema.json"
# A duration's unit, in seconds: the manifest schema's $defs/duration.
_UNIT_S = {"m": 60, "h": 3600, "d": 86400}
# A memory's unit, in bytes: the manifest schema's world/memory pattern.
_UNIT_B = {"MiB": 2**20, "GiB": 2**30}


class InvalidSettings(Exception):
    """The manifest or secrets file cannot be read or breaks its schema."""


@dataclass(frozen=True)
class Limits:
    """A world's resource limits on its game runtime's container."""

    memory_b: int
    cpus: int


@dataclass(frozen=True)
class World:
    name: str
    port: int
    # Never in a repr, so no log line or test diff can carry it.
    password: str | None = field(repr=False)
    limits: Limits


@dataclass(frozen=True)
class Backups:
    # The host folder, as the manifest names it: relative to the install folder unless absolute.
    path: str
    every_s: int
    keep: int
    keep_daily: int


@dataclass(frozen=True)
class Updates:
    policy: str
    every_s: int


@dataclass(frozen=True)
class Commands:
    enabled: bool
    world_per_minute: int
    player_per_minute: int
    expire_after_s: int
    teleport: bool


@dataclass(frozen=True)
class Settings:
    """Everything the manifest and secrets say, defaults filled in. Worlds sort by name."""

    worlds: tuple[World, ...]
    web_map_port: int
    backups: Backups
    updates: Updates
    commands: Commands


def load(install: Path, schemas: Schemas) -> Settings:
    """The install's settings. The secrets file is optional; the manifest is not."""
    manifest = _read(install / MANIFEST_TOML, MANIFEST_SCHEMA, schemas)
    secrets_path = install / SECRETS_TOML
    secrets = _read(secrets_path, SECRETS_SCHEMA, schemas, secret=True) if secrets_path.exists() else {}
    schema = schemas.document(MANIFEST_SCHEMA)
    world_keys = cast(dict[str, dict[str, Any]], schema["$defs"]["world"]["properties"])
    default_web_map_port = cast(int, schema["properties"]["web_map"]["properties"]["port"]["default"])

    world_tables = cast(dict[str, dict[str, Any]], manifest["world"])
    world_secrets = cast(dict[str, dict[str, Any]], secrets.get("world", {}))
    unknown = sorted(set(world_secrets) - set(world_tables))
    if unknown:
        raise InvalidSettings(f"{SECRETS_TOML} names world {unknown[0]!r}, which {MANIFEST_TOML} does not")
    worlds = tuple(
        World(
            name=name,
            port=cast(int, world_tables[name].get("port", world_keys["port"]["default"])),
            password=cast(str | None, world_secrets.get(name, {}).get("password")),
            limits=Limits(
                memory_b=_bytes(
                    name,
                    world_keys["memory"],
                    cast(str, world_tables[name].get("memory", world_keys["memory"]["default"])),
                ),
                cpus=cast(int, world_tables[name].get("cpus", world_keys["cpus"]["default"])),
            ),
        )
        for name in sorted(world_tables)
    )
    web_map = cast(dict[str, Any], manifest.get("web_map", {}))
    backups = _table(manifest, schema, "backups")
    updates = _table(manifest, schema, "updates")
    commands = _table(manifest, schema, "commands")
    verb_keys = cast(dict[str, dict[str, Any]], schema["properties"]["commands"]["properties"]["verbs"]["properties"])
    given_verbs = cast(dict[str, object], cast(dict[str, Any], manifest.get("commands", {})).get("verbs", {}))
    world_per_minute = cast(int, commands["world_per_minute"])
    player_per_minute = cast(int, commands["player_per_minute"])
    if player_per_minute > world_per_minute:
        raise InvalidSettings(
            f"{MANIFEST_TOML} at commands/player_per_minute: {player_per_minute} "
            f"is above commands/world_per_minute, {world_per_minute}"
        )
    return Settings(
        worlds=worlds,
        web_map_port=cast(int, web_map.get("port", default_web_map_port)),
        backups=Backups(
            # Normalized, so ./backups and backups/ name the folder backups does.
            path=posixpath.normpath(cast(str, backups["path"])),
            every_s=_seconds(schema, "backups", "every", cast(str, backups["every"])),
            keep=cast(int, backups["keep"]),
            keep_daily=cast(int, backups["keep_daily"]),
        ),
        updates=Updates(
            policy=cast(str, updates["policy"]),
            every_s=_seconds(schema, "updates", "every", cast(str, updates["every"])),
        ),
        commands=Commands(
            enabled=cast(bool, commands["enabled"]),
            world_per_minute=world_per_minute,
            player_per_minute=player_per_minute,
            expire_after_s=_seconds(schema, "commands", "expire_after", cast(str, commands["expire_after"])),
            teleport=cast(bool, given_verbs.get("teleport", verb_keys["teleport"]["default"])),
        ),
    )


def _table(manifest: Mapping[str, Any], schema: Mapping[str, Any], name: str) -> dict[str, object]:
    """A table of the manifest, each key it leaves out taken from the schema's default."""
    # A sub-table, such as commands.verbs, is left to its reader.
    keys = cast(dict[str, dict[str, Any]], schema["properties"][name]["properties"])
    given = cast(dict[str, object], manifest.get(name, {}))
    return {key: given.get(key, spec["default"]) for key, spec in keys.items() if "properties" not in spec}


def _seconds(schema: Mapping[str, Any], table: str, key: str, text: str) -> int:
    """A duration the schema has matched, in seconds, held to the range its x-seconds states."""
    match = re.fullmatch(r"([0-9]+)([mhd])", text)
    if match is None:
        raise InvalidSettings(f"{MANIFEST_TOML} at {table}/{key}: {text!r} is no duration")
    seconds = int(match[1]) * _UNIT_S[match[2]]
    bounds = cast(dict[str, int], schema["properties"][table]["properties"][key]["x-seconds"])
    if not bounds["minimum"] <= seconds <= bounds["maximum"]:
        raise InvalidSettings(
            f"{MANIFEST_TOML} at {table}/{key}: {text!r} is outside "
            f"{duration(bounds['minimum'])} to {duration(bounds['maximum'])}"
        )
    return seconds


def parse_memory(text: str) -> int | None:
    """A memory as the manifest writes it, such as 6GiB, in bytes; None for text that is no memory."""
    match = re.fullmatch(r"([0-9]+)(MiB|GiB)", text)
    return None if match is None else int(match[1]) * _UNIT_B[match[2]]


def _bytes(world: str, spec: Mapping[str, Any], text: str) -> int:
    """A memory the schema has matched, in bytes, held to the range its x-bytes states."""
    size = parse_memory(text)
    if size is None:
        raise InvalidSettings(f"{MANIFEST_TOML} at world/{world}/memory: {text!r} is no memory")
    bounds = cast(dict[str, int], spec["x-bytes"])
    if not bounds["minimum"] <= size <= bounds["maximum"]:
        raise InvalidSettings(
            f"{MANIFEST_TOML} at world/{world}/memory: {text!r} is outside "
            f"{_memory_text(bounds['minimum'])} to {_memory_text(bounds['maximum'])}"
        )
    return size


def _memory_text(size: int) -> str:
    """A memory as the manifest writes it, in the largest unit that divides it."""
    for unit, bytes_ in sorted(_UNIT_B.items(), key=lambda item: -item[1]):
        if size % bytes_ == 0:
            return f"{size // bytes_}{unit}"
    return f"{size}B"


def duration(seconds: int) -> str:
    """Seconds as the manifest writes them, in the largest unit that divides them."""
    for unit, size in sorted(_UNIT_S.items(), key=lambda item: -item[1]):
        if seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def _read(path: Path, schema: str, schemas: Schemas, *, secret: bool = False) -> dict[str, Any]:
    try:
        document = tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise InvalidSettings(f"{path.name}: {error}") from error
    problem = schemas.problem(schema, document, secret=secret)
    if problem is not None:
        raise InvalidSettings(f"{path.name} {problem}")
    return document
