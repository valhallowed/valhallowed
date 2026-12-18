"""The broker's rules over a store in memory, with the same meaning as the command table's
(data/src/vhd_data/broker.py, Ledger): the recorded sessions replayed through them, and the cases
no session shows."""

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from vhd_data.documents import validator
from vhd_data.rules import Row, Rules, Store, parse
from vhd_data.test_commands import EACH, RECORDED, Recorded
from vhd_data.test_documents import CONTRACTS

# Every answer the broker gives a request is held to the contract it answers with.
ISSUED = validator(CONTRACTS / "broker.issued.schema.json")


class Memory:
    """The command table in memory, for the tests."""

    def __init__(self, present: dict[str, set[str]] | None = None) -> None:
        self.rows: list[Row] = []
        self.present_players: dict[str, set[str]] = present or {}

    def add(self, row: Row) -> None:
        self.rows.append(row)

    def requests_since(self, issuer_player: str, since: datetime) -> int:
        return sum(1 for r in self.rows if r.issuer and r.issuer.get("player") == issuer_player and r.issued_at > since)

    def created_since(self, world: str, since: datetime) -> int:
        return sum(1 for r in self.rows if r.world == world and r.key is not None and r.issued_at > since)

    def present(self, world: str, player: str) -> bool:
        return player in self.present_players.get(world, set())

    def expire(self, now: datetime) -> int:
        expiring = [i for i, r in enumerate(self.rows) if r.state == "created" and r.expires_at and r.expires_at <= now]
        for i in expiring:
            self.rows[i] = replace(self.rows[i], state="expired", reason="expired", finished_at=now)
        return len(expiring)

    def due(self, world: str, now: datetime, limit: int) -> list[Row]:
        found = [
            r
            for r in self.rows
            if r.world == world and r.state in ("created", "handed") and r.expires_at and r.expires_at > now
        ]
        return found[:limit]

    def hand(self, keys: Sequence[str], now: datetime) -> None:
        for i, r in enumerate(self.rows):
            if r.key in keys and r.state in ("created", "handed"):
                self.rows[i] = replace(r, state="handed", handed_at=r.handed_at or now)

    def find(self, key: str) -> Row | None:
        return next((r for r in self.rows if r.key == key), None)

    def finish(self, key: str, state: str, reason: str | None, detail: str | None, now: datetime) -> None:
        for i, r in enumerate(self.rows):
            if r.key == key and r.state == "handed":
                self.rows[i] = replace(r, state=state, reason=reason, detail=detail, finished_at=now)


WORLD = "Meadowfold"


def same(recorded: Any, answered: Any, keys: dict[str, str]) -> bool:
    """Whether the broker answered what the session recorded, its keys apart, which are random: a
    recorded key matches the one the broker gave in its place."""
    if isinstance(recorded, dict) and isinstance(answered, dict):
        if set(recorded) != set(answered):
            return False
        return all(
            same(recorded[name], answered[name], keys)
            if name != "key"
            else keys.setdefault(recorded[name], answered[name]) == answered[name]
            for name in recorded
        )
    if isinstance(recorded, list) and isinstance(answered, list):
        return len(recorded) == len(answered) and all(same(r, a, keys) for r, a in zip(recorded, answered, strict=True))
    return bool(recorded == answered)


def replay(
    recorded: Recorded, store: Store | None = None, world: str = WORLD
) -> tuple[Store, Rules, dict[str, str], dict[int, Row]]:
    """Every message the session sends the broker, in order, at its time; each answer the broker gives
    checked against the session's. Returns the store, the rules, the keys the broker gave for the
    session's, and the row each issue made, by the message's place in the session."""
    memory: Store = store or Memory({world: set(recorded.players)})
    rules = Rules(memory, CONTRACTS)
    keys: dict[str, str] = {}
    made: dict[int, Row] = {}
    messages = recorded.messages
    for place, message in enumerate(messages):
        if message["direction"] != "to-broker" or message.get("lost"):
            continue
        now = recorded.time(message)
        answer = messages[place + 1] if place + 1 < len(messages) else None
        if message.get("poll"):
            given = rules.poll(world, now)
            assert answer is not None and answer["contract"] == "broker.commands"
            if not answer.get("invalid"):
                assert same(answer["body"], given, keys), (place, given)
        elif message["contract"] == "broker.issue":
            given = rules.issue(world, json.dumps(message["body"]).encode(), recorded.settings, now)
            if "refused" in given:
                # A refusal is final as answered: its audit is the answer's reason.
                made[place] = Row(world, "refused", now, reason=given["refused"]["reason"])
            assert answer is not None and answer["contract"] == "broker.issued"
            expected = json.loads(json.dumps(answer["body"]))
            ISSUED.validate(given)
            if expected.get("refused", {}).get("reason") == "malformed":
                # The detail names what broke the contract in the validator's words, which the
                # recording cannot know.
                given["refused"]["detail"] = expected["refused"]["detail"]
            assert same(expected, given, keys), (place, given)
        elif message["contract"] == "broker.outcome":
            if message["body"]["key"] not in keys:
                # A command only a broker that broke its contract would hand: plugin-side material.
                continue
            body = {**message["body"], "key": keys[message["body"]["key"]]}
            assert rules.outcome(world, json.dumps(body).encode(), now) == (204, None), place
    return memory, rules, keys, made


@EACH
def test_each_recorded_session_replays_through_the_broker_to_its_audit(recorded: Recorded) -> None:
    check_audit(recorded, *replay(recorded))


def check_audit(recorded: Recorded, memory: Store, rules: Rules, keys: dict[str, str], made: dict[int, Row]) -> None:
    """The session's audit, as the store ends it: each command's state and reason."""
    # Commands that only a broker breaking its contract would hand are the plugin's material.
    planted = {
        command["key"]
        for m in recorded.messages
        if m.get("contract") == "broker.commands" and m.get("invalid")
        for command in m["body"]["commands"]
    }
    for entry in recorded.audit:
        if entry.get("key") in planted:
            continue
        row = memory.find(keys[entry["key"]]) if "key" in entry else made[entry["of"]]
        assert row is not None, entry
        assert row.state == entry["state"], (entry, row)
        assert row.reason == entry.get("reason"), (entry, row)


def test_a_report_again_of_a_finished_command_is_taken_as_the_first() -> None:
    recorded = next(r for r in RECORDED if r.name == "replayed-key")
    memory, rules, keys, _ = replay(recorded)
    (key,) = keys.values()
    end = recorded.start + timedelta(seconds=30)

    again = json.dumps({"contract": 1, "key": key, "outcome": "refused", "reason": "failed"}).encode()
    assert rules.outcome(WORLD, again, end) == (204, None)
    row = memory.find(key)
    assert row is not None and row.state == "ran"
    assert rules.counts.ran == 1


def test_an_outcome_for_a_command_not_handed_to_the_world_is_refused() -> None:
    recorded = next(r for r in RECORDED if r.name == "teleport-run")
    memory = Memory({WORLD: set(recorded.players), "Ashwake": set(recorded.players)})
    rules = Rules(memory, CONTRACTS)
    issue = next(m for m in recorded.messages if m.get("contract") == "broker.issue")
    created = rules.issue(WORLD, json.dumps(issue["body"]).encode(), recorded.settings, recorded.start)
    key = created["command"]["key"]
    report = json.dumps({"contract": 1, "key": key, "outcome": "ran"}).encode()

    # Not handed yet, then handed to its world but reported by another.
    assert rules.outcome(WORLD, report, recorded.start)[0] == 409
    rules.poll(WORLD, recorded.start)
    assert rules.outcome("Ashwake", report, recorded.start)[0] == 409
    assert rules.outcome(WORLD, report, recorded.start) == (204, None)


def test_two_players_share_one_world_budget() -> None:
    first, second = "Steam_76561190000000701", "Steam_76561190000000702"
    rules = Rules(Memory({WORLD: {first, second}}), CONTRACTS)
    settings = {
        "enabled": True,
        "world_per_minute": 3,
        "player_per_minute": 3,
        "expire_after_s": 60,
        "verbs": {"teleport": True},
    }
    at = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)

    def banner(player: str, second_of: int) -> dict[str, Any]:
        body = {
            "contract": 1,
            "issuer": {"kind": "player", "player": player},
            "verb": "banner",
            "args": {"text": "Hi."},
        }
        return rules.issue(WORLD, json.dumps(body).encode(), settings, at + timedelta(seconds=second_of))

    assert "command" in banner(first, 0)
    assert "command" in banner(second, 1)
    assert "command" in banner(first, 2)
    assert banner(second, 3)["refused"]["reason"] == "world-budget"
    # A minute on, the budget is whole again.
    assert "command" in banner(second, 61)


@pytest.mark.parametrize(
    ("body", "whispered"),
    [
        (
            b'{"contract": 1, "issuer": {"kind": "player", "player": "Steam_76561190000000701"}, "verb": "teleport",'
            b' "player": "Steam_76561190000000701", "args": {"x": NaN, "z": 1}}',
            False,
        ),
        (
            b'{"contract": 1, "issuer": {"kind": "player", "player": "Steam_76561190000000701"}, "verb": "teleport",'
            b' "player": "Steam_76561190000000701", "args": {"x": Infinity, "z": 1}}',
            False,
        ),
        (b"not json", False),
        (b'{"contract": 1, "verb": "banner", "args": {"text": "Hi."}}', False),
        # The validator's message quotes the text rule's pattern, and the key, both with < and >.
        (
            b'{"contract": 1, "issuer": {"kind": "player", "player": "Steam_76561190000000701"}, "verb": "banner",'
            b' "args": {"text": "<b>Hi.</b>"}}',
            True,
        ),
        (
            b'{"contract": 1, "issuer": {"kind": "player", "player": "Steam_76561190000000701"}, "verb": "teleport",'
            b' "player": "Steam_76561190000000701", "args": {"x": 1, "z": 1}, "<x>": 1}',
            True,
        ),
    ],
)
def test_a_malformed_request_is_audited_and_whispered_only_to_a_player_issuer(body: bytes, whispered: bool) -> None:
    """NaN and Infinity make a body no JSON, so its issuer cannot be read, and it gets no whisper."""
    memory = Memory({WORLD: {"Steam_76561190000000701"}})
    rules = Rules(memory, CONTRACTS)
    settings = {
        "enabled": True,
        "world_per_minute": 60,
        "player_per_minute": 10,
        "expire_after_s": 60,
        "verbs": {"teleport": True},
    }

    answer = rules.issue(WORLD, body, settings, datetime(2026, 12, 1, tzinfo=UTC))

    ISSUED.validate(answer)
    assert answer["refused"]["reason"] == "malformed"
    assert ("whisper" in answer["refused"]) == whispered
    (row,) = memory.rows
    assert (row.state, row.reason, row.key) == ("refused", "malformed", None)


def test_nan_and_infinity_are_not_json() -> None:
    for text in (b"NaN", b"[Infinity]", b'{"x": -Infinity}'):
        with pytest.raises(ValueError, match="not JSON"):
            parse(text)


def test_commands_switched_off_refuse_every_verb_with_their_own_whisper() -> None:
    player = "Steam_76561190000000701"
    rules = Rules(Memory({WORLD: {player}}), CONTRACTS)
    settings = {
        "enabled": False,
        "world_per_minute": 60,
        "player_per_minute": 10,
        "expire_after_s": 60,
        "verbs": {"teleport": True},
    }
    body = {"contract": 1, "issuer": {"kind": "player", "player": player}, "verb": "banner", "args": {"text": "Hi."}}

    answer = rules.issue(WORLD, json.dumps(body).encode(), settings, datetime(2026, 12, 1, tzinfo=UTC))

    assert answer["refused"] == {
        "reason": "switched-off",
        "detail": "in-game commands are switched off",
        "whisper": "Commands are switched off on this server.",
    }


@pytest.mark.parametrize(
    "body",
    [
        b'{"contract": 1, "issuer": {"kind": "player", "player": "Steam_76561190000000701"}, "verb": "teleport",'
        b' "player": "Steam_76561190000000701", "args": {"x": 1e999, "z": 1}}',
        b'{"contract": 1, "issuer": {"kind": "player", "player": "Steam_76561190000000701"}, "verb": "tele\\u0000port",'
        b' "args": {}}',
        b'{"contract": 1, "issuer": {"kind": "player", "player": "Steam_76561190000000701"}, "verb": "banner",'
        b' "args": {"text": "lone \\ud800 half"}}',
        b"",
        b"[" * 16000,
    ],
)
def test_a_number_too_large_a_nul_a_lone_surrogate_or_nothing_is_malformed_and_audited(body: bytes) -> None:
    memory = Memory({WORLD: {"Steam_76561190000000701"}})
    rules = Rules(memory, CONTRACTS)
    settings = {
        "enabled": True,
        "world_per_minute": 60,
        "player_per_minute": 10,
        "expire_after_s": 60,
        "verbs": {"teleport": True},
    }

    answer = rules.issue(WORLD, body, settings, datetime(2026, 12, 1, tzinfo=UTC))

    assert answer["refused"]["reason"] == "malformed"
    (row,) = memory.rows
    assert (row.state, row.reason, row.args, row.verb) == ("refused", "malformed", None, None)
