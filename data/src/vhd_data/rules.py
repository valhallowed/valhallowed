"""The broker's decisions (B3), apart from HTTP and the database: what it creates or refuses for a
request, what it hands a world's poll, and what it records of an outcome. docs/architecture.md
§ Data layer says why each rule is as it is.

A request is checked in one order, and refused for the first check it fails: malformed,
player-absent, not-permitted, issuer-rate, not-allowlisted, switched-off, world-budget. Every
request is audited, as a command or as a refusal; a request from no world of the install is not,
since it names no world, and never reaches this module.
"""

import json
import math
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from jsonschema import Draft202012Validator

from vhd_data.documents import Validator, problem, validator

ISSUE_SCHEMA = "broker.issue.schema.json"
OUTCOME_SCHEMA = "broker.outcome.schema.json"
# The window a rate and a budget count over.
WINDOW = timedelta(minutes=1)
# A poll hands at most this many commands (broker.commands).
POLL_MAX = 100
# Which verb a player may issue: a whisper is the broker's own reply, which no player issues.
PLAYER_VERBS = frozenset({"teleport", "banner"})
# Verbs the game applies with no check, which a player may aim only at themself; each also needs
# its switch in [commands.verbs].
UNGUARDED = frozenset({"teleport"})
# What a command that names a player answers them with: the broker owns the wording (B3).
REPLIES: Mapping[str, Mapping[str, str]] = {
    "teleport": {"ran": "Teleported.", "refused": "The teleport did not run."},
}
# What a player is whispered when a request of theirs is refused at issue.
WHISPERS: Mapping[str, str] = {
    "not-allowlisted": "That command is not available.",
    "switched-off": "Teleporting is switched off on this server.",
    "malformed": "Give two numbers: !t x z.",
    "issuer-rate": "Slow down; try again in a minute.",
    "player-absent": "That player is not in this world.",
    "not-permitted": "You can only teleport yourself.",
    "world-budget": "The world is busy; try again in a minute.",
}
COMMANDS_OFF = "Commands are switched off on this server."
DETAIL_MAX = 200


class Malformed(ValueError):
    """A body that is no JSON the contracts allow: NaN and Infinity, which JSON does not allow,
    included."""


def parse(body: bytes) -> object:
    """A request's body, read strictly: bad UTF-8, NaN, Infinity, a number too large to be finite,
    or anything else JSON does not allow is malformed, and so is a NUL or a lone surrogate in any
    string, which neither the database nor the game takes."""

    def refuse(constant: str) -> object:
        raise Malformed(f"{constant} is not JSON")

    def finite(text: str) -> float:
        number = float(text)
        if not math.isfinite(number):
            raise Malformed(f"{text[:20]} is no finite number")
        return number

    try:
        document = json.loads(body.decode("utf-8"), parse_constant=refuse, parse_float=finite)
        _clean(document)
    except (UnicodeDecodeError, ValueError) as error:
        raise Malformed(str(error)) from None
    except RecursionError:
        raise Malformed("nested too deeply") from None
    return document


def _clean(value: object) -> None:
    """Refuse a NUL or a lone surrogate anywhere in a parsed document, keys included."""
    if isinstance(value, str):
        if "\x00" in value or any("\ud800" <= c <= "\udfff" for c in value):
            raise Malformed("a string holds a NUL or a lone surrogate")
    elif isinstance(value, dict):
        for key, item in value.items():
            _clean(key)
            _clean(item)
    elif isinstance(value, list):
        for item in value:
            _clean(item)


def stamp(at: datetime) -> str:
    """A time as B3 writes it: UTC, to the second."""
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Row:
    """One command or refusal as the store keeps it."""

    world: str
    state: str
    issued_at: datetime
    issuer: dict[str, Any] | None = None
    verb: str | None = None
    player: str | None = None
    args: dict[str, Any] | None = None
    key: str | None = None
    reply: dict[str, str] | None = None
    reason: str | None = None
    detail: str | None = None
    expires_at: datetime | None = None
    handed_at: datetime | None = None
    finished_at: datetime | None = None

    def command(self) -> dict[str, Any]:
        """The row as broker.commands hands it."""
        if self.key is None or self.expires_at is None:
            raise ValueError("a refusal at issue is no command")
        command: dict[str, Any] = {"key": self.key, "verb": self.verb, "args": self.args}
        if self.player is not None:
            command["player"] = self.player
        command["issued_at"] = stamp(self.issued_at)
        command["expires_at"] = stamp(self.expires_at)
        if self.reply:
            command["reply"] = self.reply
        return command


class Store(Protocol):
    """Where the broker keeps its rows: the database, or memory in the tests."""

    def add(self, row: Row) -> None: ...
    def requests_since(self, issuer_player: str, since: datetime) -> int: ...
    def created_since(self, world: str, since: datetime) -> int: ...
    def present(self, world: str, player: str) -> bool: ...
    def expire(self, now: datetime) -> int: ...
    def due(self, world: str, now: datetime, limit: int) -> list[Row]: ...
    def hand(self, keys: Sequence[str], now: datetime) -> None: ...
    def find(self, key: str) -> Row | None: ...
    def finish(self, key: str, state: str, reason: str | None, detail: str | None, now: datetime) -> None: ...


@dataclass
class Counts:
    issued: int = 0
    ran: int = 0
    refused: int = 0
    expired: int = 0


@dataclass
class Rules:
    """The broker's decisions, over a store, for the [commands] settings it holds."""

    store: Store
    contracts: Path
    counts: Counts = field(default_factory=Counts)

    def __post_init__(self) -> None:
        self._issue: Draft202012Validator = validator(self.contracts / ISSUE_SCHEMA)
        self._outcome: Draft202012Validator = validator(self.contracts / OUTCOME_SCHEMA)

    def issue(self, world: str, body: bytes, commands: Mapping[str, Any], now: datetime) -> dict[str, Any]:
        """A request from world's container: the broker.issued answer, the request audited either way."""
        try:
            document = parse(body)
        except Malformed as error:
            return self._refuse(world, None, Refusal("malformed", _detail(str(error))), now)
        found = problem(self._issue, document)
        if found is not None:
            return self._refuse(world, document, Refusal("malformed", _detail(found)), now)
        request: dict[str, Any] = document  # type: ignore[assignment]
        refusal = self._check(world, request, commands, now)
        if refusal is not None:
            return self._refuse(world, request, refusal, now)
        verb, player = request["verb"], request.get("player")
        row = Row(
            world=world,
            state="created",
            issued_at=now,
            issuer=request["issuer"],
            verb=verb,
            player=player,
            args=request["args"],
            key=secrets.token_hex(16),
            reply=dict(REPLIES[verb]) if player is not None and verb in REPLIES else None,
            expires_at=now + timedelta(seconds=commands["expire_after_s"]),
        )
        self.store.add(row)
        self.counts.issued += 1
        return {"contract": 1, "command": row.command()}

    def _check(
        self, world: str, request: dict[str, Any], commands: Mapping[str, Any], now: datetime
    ) -> "Refusal | None":
        """The first check a request that meets broker.issue fails, in the broker's order, or None."""
        verb, player = request["verb"], request.get("player")
        issuer_player: str = request["issuer"]["player"]
        checks: list[tuple[Callable[[], bool], Callable[[], Refusal]]] = [
            (
                lambda: player is not None and not self.store.present(world, player),
                lambda: Refusal("player-absent", "the player is not in the world"),
            ),
            (
                lambda: verb in UNGUARDED and player != issuer_player,
                lambda: Refusal("not-permitted", f"a player may {verb} only themself"),
            ),
            (
                lambda: self.store.requests_since(issuer_player, now - WINDOW) >= commands["player_per_minute"],
                lambda: Refusal("issuer-rate", "the player is over their rate of commands"),
            ),
            (
                lambda: verb not in PLAYER_VERBS,
                lambda: Refusal("not-allowlisted", f"{verb} is not allow-listed"),
            ),
            (
                lambda: not commands["enabled"],
                lambda: Refusal("switched-off", "in-game commands are switched off", COMMANDS_OFF),
            ),
            (
                lambda: verb in UNGUARDED and not commands["verbs"].get(verb, False),
                lambda: Refusal("switched-off", f"{verb} is switched off for this install"),
            ),
            (
                lambda: self.store.created_since(world, now - WINDOW) >= commands["world_per_minute"],
                lambda: Refusal("world-budget", "the world's budget of commands for this minute is spent"),
            ),
        ]
        return next((refusal() for fails, refusal in checks if fails()), None)

    def poll(self, world: str, now: datetime) -> dict[str, Any]:
        """A world's poll: its due commands, oldest first, each marked handed."""
        self.sweep(now)
        rows = self.store.due(world, now, POLL_MAX)
        self.store.hand([row.key for row in rows if row.key is not None], now)
        return {"contract": 1, "commands": [row.command() for row in rows]}

    def outcome(self, world: str, body: bytes, now: datetime) -> tuple[int, dict[str, Any] | None]:
        """A world's report of one command it was handed: the HTTP status, and an error to answer
        with. A report again of a command it finished is taken as the first, as a lost answer may
        make the plugin send it twice."""
        try:
            document = parse(body)
        except Malformed as error:
            return 400, {"error": _detail(str(error))}
        found = problem(self._outcome, document)
        if found is not None:
            return 400, {"error": found}
        report: dict[str, Any] = document  # type: ignore[assignment]
        row = self.store.find(report["key"])
        if row is None or row.world != world or row.state not in ("handed", "ran", "refused"):
            return 409, {"error": "no command with that key was handed to this world"}
        if row.state != "handed":
            return 204, None
        self.store.finish(row.key, report["outcome"], report.get("reason"), report.get("detail"), now)  # type: ignore[arg-type]
        if report["outcome"] == "ran":
            self.counts.ran += 1
        else:
            self.counts.refused += 1
        return 204, None

    def sweep(self, now: datetime) -> None:
        """Record as expired every command whose time to be handed over has passed unhanded."""
        self.counts.expired += self.store.expire(now)

    def _refuse(self, world: str, document: object, refusal: "Refusal", now: datetime) -> dict[str, Any]:
        request = document if isinstance(document, dict) else {}
        issuer = _issuer(document)
        self.store.add(
            Row(
                world=world,
                state="refused",
                issued_at=now,
                issuer=issuer,
                verb=_text(request.get("verb")),
                player=_text(request.get("player")),
                args=request.get("args") if isinstance(request.get("args"), dict) else None,
                reason=refusal.reason,
                detail=refusal.detail,
                finished_at=now,
            )
        )
        self.counts.refused += 1
        refused: dict[str, Any] = {"reason": refusal.reason, "detail": refusal.detail}
        # A whisper exactly when the issuer is a player whose id could be read.
        if issuer is not None:
            refused["whisper"] = refusal.whisper or WHISPERS[refusal.reason]
        return {"contract": 1, "refused": refused}


@dataclass(frozen=True)
class Refusal:
    """Why a request is refused at issue, and, where it is not the reason's own, the whisper."""

    reason: str
    detail: str
    whisper: str | None = None


def _issuer(document: object) -> dict[str, Any] | None:
    """The request's issuer, when it is a player issuer whose id can be read."""
    if not isinstance(document, dict):
        return None
    issuer = document.get("issuer")
    if not isinstance(issuer, dict) or issuer.get("kind") != "player" or not isinstance(issuer.get("player"), str):
        return None
    if problem(_PLAYER_ID, issuer["player"]) is not None:
        return None
    return {"kind": "player", "player": issuer["player"]}


def _text(value: object) -> str | None:
    return value[:DETAIL_MAX] if isinstance(value, str) else None


def _detail(text: str) -> str:
    """A detail as B3 takes one: printable, no angle brackets, cut to its length. A validator's
    message can quote the contract's own pattern, which names them."""
    line = " ".join("".join(c if c.isprintable() and c not in "<>" else " " for c in text).split())
    return (line or "malformed")[:DETAIL_MAX]


_PLAYER_ID = Validator({"type": "string", "pattern": "^Steam_[0-9]{17}$"})
