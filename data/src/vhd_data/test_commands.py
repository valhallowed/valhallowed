"""The recorded command sessions (commands/*.json): synthesized exchanges between a world's plugin
and the broker (B3), acceptance material for the broker and the plugin's executor. Each file holds
the messages in the order and at the offset in seconds from the session's start that they were
sent, and the audit each command should end with. Every player id is below the first real Steam
account id (76561197960265728), so no material can ever carry a real account. A message marked
"invalid" breaks its contract on purpose, which is what the receiver must refuse; one marked "lost"
never arrives. These tests need no database."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from jsonschema import ValidationError

from vhd_data.documents import validator
from vhd_data.test_documents import CONTRACTS

COMMANDS = Path(__file__).resolve().parent / "commands"
PLAYER_ID = r"^Steam_[0-9]{17}$"
CONTRACT_OF = {
    "issue": "broker.issue",
    "issued": "broker.issued",
    "commands": "broker.commands",
    "outcome": "broker.outcome",
}
# What each contract is sent as: toward the broker, or from it.
DIRECTION = {
    "broker.issue": "to-broker",
    "broker.issued": "from-broker",
    "broker.commands": "from-broker",
    "broker.outcome": "to-broker",
}
FIRST_REAL_ACCOUNT = 76561197960265728
# States only the broker records, so no contract names them: a command never handed over before
# its expiry, and one handed over that has no outcome yet. No session shows the second.
EXPIRED = "expired"
HANDED = "handed"
TIME = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]Z$")


@dataclass(frozen=True)
class Recorded:
    name: str
    start: datetime
    messages: list[dict[str, Any]]
    audit: list[dict[str, Any]]
    # The [commands] settings the session is recorded under, as the broker's generation carries
    # them, and the players in the world while it runs.
    settings: dict[str, Any]
    players: list[str]

    def time(self, message: dict[str, Any]) -> datetime:
        return self.start + timedelta(seconds=message["at_s"])

    def bodies(self, contract: str) -> list[dict[str, Any]]:
        return [m["body"] for m in self.messages if m.get("contract") == contract and not m.get("invalid")]

    def handed(self) -> list[tuple[datetime, dict[str, Any]]]:
        """Every command a poll handed over, with when, as the plugin saw it (an invalid message too)."""
        return [
            (self.time(m), command)
            for m in self.messages
            if m.get("contract") == "broker.commands"
            for command in m["body"]["commands"]
        ]


def _time(value: str) -> datetime:
    assert TIME.fullmatch(value), value
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def recorded_sessions() -> list[Recorded]:
    sessions = []
    for path in sorted(COMMANDS.glob("*.json")):
        material = json.loads(path.read_text())
        sessions.append(
            Recorded(
                path.stem,
                _time(material["start"]),
                material["messages"],
                material["audit"],
                material["settings"],
                material["players"],
            )
        )
    return sessions


def _enum(contract: str, *path: str) -> set[str]:
    node: Any = json.loads((CONTRACTS / f"{contract}.schema.json").read_text())
    for step in path:
        node = node[step]
    return set(node["enum"])


ISSUE_REASONS = _enum("broker.issued", "properties", "refused", "properties", "reason")
OUTCOMES = _enum("broker.outcome", "properties", "outcome")
OUTCOME_REASONS = _enum("broker.outcome", "properties", "reason")

RECORDED = recorded_sessions()
EACH = pytest.mark.parametrize("recorded", RECORDED, ids=lambda recorded: recorded.name)


def test_there_are_six_recorded_sessions() -> None:
    assert [recorded.name for recorded in RECORDED] == [
        "expires-while-down",
        "refused-at-issue",
        "refused-by-plugin",
        "replayed-key",
        "teleport-run",
        "world-over-budget",
    ]


@EACH
def test_every_message_meets_its_contract_or_is_marked_invalid(recorded: Recorded) -> None:
    for message in recorded.messages:
        if "contract" not in message:
            continue
        contract = validator(CONTRACTS / f"{message['contract']}.schema.json")
        if message.get("invalid"):
            with pytest.raises(ValidationError):
                contract.validate(message["body"])
        else:
            contract.validate(message["body"])


@EACH
def test_messages_go_the_way_their_contract_does_oldest_first(recorded: Recorded) -> None:
    assert [m["at_s"] for m in recorded.messages] == sorted(m["at_s"] for m in recorded.messages)
    for message in recorded.messages:
        expected = DIRECTION.get(message.get("contract", ""), "to-broker")  # a poll has no body
        assert message["direction"] == expected
        assert ("poll" in message) != ("contract" in message)


@EACH
def test_a_command_is_handed_over_only_while_it_is_due(recorded: Recorded) -> None:
    created = {c["key"]: c for body in recorded.bodies("broker.issued") if "command" in body for c in [body["command"]]}
    for when, command in recorded.handed():
        assert _time(command["issued_at"]) <= when < _time(command["expires_at"])
        if command["key"] in created:
            assert command == created[command["key"]]


@EACH
def test_an_outcome_reports_a_command_that_was_handed(recorded: Recorded) -> None:
    handed = {command["key"] for _, command in recorded.handed()}
    for body in recorded.bodies("broker.outcome"):
        assert body["key"] in handed


def test_the_keys_are_never_reused_and_the_players_are_synthetic() -> None:
    keys = [
        body["command"]["key"]
        for recorded in RECORDED
        for body in recorded.bodies("broker.issued")
        if "command" in body
    ]
    assert keys
    assert len(set(keys)) == len(keys)
    players = [
        player
        for recorded in RECORDED
        for message in recorded.messages
        for player in re.findall(r"Steam_[0-9A-Za-z]+", json.dumps(message))
    ]
    assert players
    assert all(re.fullmatch(PLAYER_ID, player) for player in players)
    assert all(int(player.removeprefix("Steam_")) < FIRST_REAL_ACCOUNT for player in players)


@EACH
def test_the_audit_names_only_states_and_reasons_the_contracts_define(recorded: Recorded) -> None:
    assert recorded.audit
    for entry in recorded.audit:
        assert entry["state"] in {*OUTCOMES, EXPIRED, HANDED}
        if entry["state"] in {"ran", HANDED}:
            assert "reason" not in entry
        elif entry["state"] == "expired":
            assert entry["reason"] == EXPIRED
        else:
            assert entry["reason"] in ISSUE_REASONS | OUTCOME_REASONS


@EACH
def test_the_audit_follows_from_the_messages(recorded: Recorded) -> None:
    for entry in recorded.audit:
        if "of" in entry:
            # A request the broker refused at issue: no command, no key.
            assert (entry["state"], entry["reason"]) == ("refused", refusal_of(recorded, entry["of"]))
            continue
        key = entry["key"]
        reports = [
            m["body"]
            for m in recorded.messages
            if m.get("contract") == "broker.outcome" and m["body"]["key"] == key and not m.get("lost")
        ]
        handed = [command for _, command in recorded.handed() if command["key"] == key]
        if entry["state"] == "expired":
            assert not handed and not reports
            created = [b["command"] for b in recorded.bodies("broker.issued") if b.get("command", {}).get("key") == key]
            assert len(created) == 1
            expiry = _time(created[0]["expires_at"])
            # A poll after the expiry does not hand it.
            assert any(m.get("contract") == "broker.commands" and recorded.time(m) >= expiry for m in recorded.messages)
        elif entry["state"] == HANDED:
            assert handed and not reports
        else:
            assert handed
            last = reports[-1]
            assert (entry["state"], entry.get("reason")) == (last["outcome"], last.get("reason"))


def refusal_of(recorded: Recorded, issue_index: int) -> str:
    """The reason the broker's answer to the request at issue_index refused it with."""
    request, answer = recorded.messages[issue_index : issue_index + 2]
    assert (request["contract"], answer["contract"]) == ("broker.issue", "broker.issued")
    assert request["at_s"] == answer["at_s"]
    return str(answer["body"]["refused"]["reason"])


def test_a_poll_hands_its_commands_oldest_first_and_an_outcome_follows_its_hand_over() -> None:
    for recorded in RECORDED:
        for message in recorded.messages:
            if message.get("contract") == "broker.commands":
                issued = [c["issued_at"] for c in message["body"]["commands"]]
                assert issued == sorted(issued)
        first_handed: dict[str, datetime] = {}
        for when, command in recorded.handed():
            first_handed.setdefault(command["key"], when)
        for message in recorded.messages:
            if message.get("contract") == "broker.outcome":
                assert first_handed[message["body"]["key"]] <= recorded.time(message)


def test_the_sessions_between_them_show_every_state_and_reason() -> None:
    entries = [entry for recorded in RECORDED for entry in recorded.audit]
    assert {entry["state"] for entry in entries} == {*OUTCOMES, EXPIRED}  # not handed
    shown = {entry["reason"] for entry in entries if "reason" in entry}
    assert shown == ISSUE_REASONS | OUTCOME_REASONS | {EXPIRED}


@EACH
def test_an_answer_follows_its_request_and_whispers_exactly_for_a_player_issuer(recorded: Recorded) -> None:
    for index, message in enumerate(recorded.messages):
        if message.get("contract") != "broker.issued":
            continue
        request = recorded.messages[index - 1]
        assert request["contract"] == "broker.issue"
        assert request["at_s"] == message["at_s"]
        refused = message["body"].get("refused")
        if refused is not None:
            assert ("whisper" in refused) == (request["body"]["issuer"]["kind"] == "player")


@EACH
def test_each_session_is_recorded_under_settings_a_broker_can_be_handed(recorded: Recorded) -> None:
    commands = validator(CONTRACTS / "broker.generation.schema.json")
    generation = {
        "contract": 1,
        "generation": 1,
        "status_url": "http://control-plane:9457/status",
        "status_interval_s": 5,
        "database": {"host": "database", "port": 5432, "name": "vhd", "user": "broker"},
        "worlds": {},
        "commands": recorded.settings,
    }
    commands.validate(generation)
    assert recorded.settings["player_per_minute"] <= recorded.settings["world_per_minute"]
    for _, command in recorded.handed():
        expiry = _time(command["expires_at"]) - _time(command["issued_at"])
        assert expiry == timedelta(seconds=recorded.settings["expire_after_s"]), command["key"]


@EACH
def test_every_issuer_and_target_named_is_a_player_of_the_world_or_meant_absent(recorded: Recorded) -> None:
    assert all(re.fullmatch(PLAYER_ID, player) for player in recorded.players)
    absent = {
        m["body"].get("player")
        for m, answer in zip(recorded.messages, recorded.messages[1:], strict=False)
        if m.get("contract") == "broker.issue"
        and answer.get("contract") == "broker.issued"
        and answer["body"].get("refused", {}).get("reason") == "player-absent"
    }
    for message in recorded.messages:
        if message.get("contract") == "broker.issue" and not message.get("invalid"):
            assert message["body"]["issuer"]["player"] in recorded.players
            if "player" in message["body"]:
                assert (message["body"]["player"] in recorded.players) != (message["body"]["player"] in absent)
