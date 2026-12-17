"""The recorded command sessions (commands/*.json): synthesized exchanges between a world's plugin
and the broker (B3), acceptance material for the broker and the plugin's executor. Each file holds
the messages in the order and at the offset in seconds from the session's start that they were
sent, and the audit each command should end with. A message marked "invalid" breaks its contract
on purpose, which is what the receiver must refuse; one marked "lost" never arrives. These tests
need no database."""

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
EXPIRED = "expired"  # a state only the broker records, so no contract names it


@dataclass(frozen=True)
class Recorded:
    name: str
    start: datetime
    messages: list[dict[str, Any]]
    audit: list[dict[str, Any]]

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
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def recorded_sessions() -> list[Recorded]:
    sessions = []
    for path in sorted(COMMANDS.glob("*.json")):
        material = json.loads(path.read_text())
        sessions.append(Recorded(path.stem, _time(material["start"]), material["messages"], material["audit"]))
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


@EACH
def test_the_audit_names_only_states_and_reasons_the_contracts_define(recorded: Recorded) -> None:
    assert recorded.audit
    for entry in recorded.audit:
        assert entry["state"] in {*OUTCOMES, EXPIRED}
        if entry["state"] == "ran":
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
            assert any(recorded.time(m) >= _time(created[0]["expires_at"]) for m in recorded.messages)
        else:
            assert handed
            last = reports[-1]
            assert (entry["state"], entry.get("reason")) == (last["outcome"], last.get("reason"))


def refusal_of(recorded: Recorded, issue_index: int) -> str:
    """The reason the broker's answer to the request at issue_index refused it with."""
    request, answer = recorded.messages[issue_index : issue_index + 2]
    assert (request["contract"], answer["contract"]) == ("broker.issue", "broker.issued")
    return str(answer["body"]["refused"]["reason"])


def test_the_sessions_between_them_show_every_state_and_reason() -> None:
    entries = [entry for recorded in RECORDED for entry in recorded.audit]
    assert {entry["state"] for entry in entries} == {*OUTCOMES, EXPIRED}
    shown = {entry["reason"] for entry in entries if "reason" in entry}
    assert shown == ISSUE_REASONS | OUTCOME_REASONS | {EXPIRED}


@EACH
def test_a_refusal_at_issue_carries_the_whisper_that_answers_the_player(recorded: Recorded) -> None:
    for body in recorded.bodies("broker.issued"):
        if "refused" in body:
            assert "whisper" in body["refused"]
