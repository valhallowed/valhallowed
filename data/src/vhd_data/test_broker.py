import json
import logging
import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest

from vhd_data.broker import Broker, Fault, Ledger, Unavailable, server
from vhd_data.documents import Reader
from vhd_data.test_documents import CONTRACTS, DATABASE, PASSWORD, STATUS_URL, write
from vhd_data.test_rules import Memory

COMMANDS_OFF = {
    "enabled": False,
    "world_per_minute": 60,
    "player_per_minute": 10,
    "expire_after_s": 60,
    "verbs": {"teleport": False},
}


def broker_documents(
    directory: Path, number: int = 1, commands: dict[str, Any] | None = None, password: str = PASSWORD
) -> None:
    generation = {
        "status_url": STATUS_URL,
        "status_interval_s": 5,
        "database": {**DATABASE, "user": "broker"},
        "worlds": {"world-meadowfold-1a2b3c": "Meadowfold"},
        "commands": commands or COMMANDS_OFF,
    }
    write(directory, generation, {"password": password}, number)


class Connection:
    """A connection that signs in, or is refused, as its test says."""

    def __init__(self, signed: list[str], password: str, refuse: bool) -> None:
        if refuse:
            raise psycopg.OperationalError("connection refused")
        signed.append(password)

    def __enter__(self) -> "Connection":
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def execute(self, statement: str) -> None:
        assert statement == "SELECT 1"


class Setup:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.clock = 0.0
        self.refuse = False
        self.signed: list[str] = []
        self.reports: list[dict[str, Any]] = []
        self.broker = Broker(
            reader=Reader("broker", directory, CONTRACTS),
            contracts=CONTRACTS,
            store=Memory(),
            connect=lambda documents: Connection(self.signed, documents.secrets["password"], self.refuse),  # type: ignore[arg-type,return-value]
            now=lambda: self.clock,
        )
        self.broker.reporter._post = lambda url, body, timeout: self.reports.append(json.loads(body))

    def step(self, seconds: float = 1.0, due: bool = True) -> None:
        """One pass of the broker's loop, a report due unless said otherwise, then the clock moves on."""
        self.broker.step(float("-inf") if due else self.clock)
        self.clock += seconds


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return Setup(tmp_path)


def test_with_no_generation_yet_the_broker_reports_nothing(setup: Setup) -> None:
    setup.step()
    assert setup.reports == []
    assert setup.broker.commands is None


def test_the_broker_reports_running_once_it_signs_in_as_its_role(setup: Setup) -> None:
    broker_documents(setup.directory)
    setup.step()

    assert setup.signed == [PASSWORD]
    (report,) = setup.reports
    assert report == {
        "contract": 1,
        "generation": 1,
        "service": "broker",
        "state": "running",
        "issued": 0,
        "ran": 0,
        "refused": 0,
        "expired": 0,
    }


def test_a_broker_the_database_refuses_is_starting_and_tries_again_with_a_backoff(setup: Setup) -> None:
    broker_documents(setup.directory)
    setup.refuse = True
    setup.step(0.5)
    setup.step(0.5)
    assert setup.reports[-1]["state"] == "starting"
    assert setup.reports[-1]["reason"].startswith("cannot reach the database: connection refused")
    setup.refuse = False
    setup.step(1.0)
    setup.step(1.0)

    assert setup.reports[-1]["state"] == "running"
    assert "reason" not in setup.reports[-1]


def test_a_commands_change_is_taken_in_place_without_signing_in_again(setup: Setup) -> None:
    broker_documents(setup.directory)
    setup.step()
    on = {**COMMANDS_OFF, "enabled": True, "verbs": {"teleport": True}}
    broker_documents(setup.directory, number=2, commands=on)
    setup.step(due=False)

    assert setup.broker.commands == on
    assert setup.signed == [PASSWORD]
    assert setup.broker.state.get() == ("running", None)


def test_a_new_password_signs_in_again(setup: Setup) -> None:
    broker_documents(setup.directory)
    setup.step()
    broker_documents(setup.directory, number=2, password="N" * 32)
    setup.step()

    assert setup.signed == [PASSWORD, "N" * 32]


def test_a_generation_that_breaks_its_contract_is_refused_and_the_one_held_kept(setup: Setup) -> None:
    broker_documents(setup.directory)
    setup.step()
    broker_documents(setup.directory, number=2, commands={**COMMANDS_OFF, "expire_after_s": 5})
    setup.step()

    assert setup.broker.commands == COMMANDS_OFF
    assert setup.reports[-1]["generation"] == 1


def test_a_database_lost_after_running_is_failing_until_it_takes_the_broker_again(setup: Setup) -> None:
    broker_documents(setup.directory)
    setup.step()
    setup.refuse = True
    setup.step()
    assert setup.reports[-1]["state"] == "failing"
    assert setup.reports[-1]["reason"].startswith("cannot reach the database")
    setup.refuse = False
    setup.step(5.0)
    setup.step()

    assert setup.reports[-1]["state"] == "running"


def test_a_running_broker_signs_in_again_only_when_a_report_is_due(setup: Setup) -> None:
    broker_documents(setup.directory)
    setup.step()
    for _ in range(3):
        setup.step(due=False)

    assert setup.signed == [PASSWORD]
    assert len(setup.reports) == 1


def test_the_loop_reports_each_interval_and_ends_once_asked_to_stop(setup: Setup) -> None:
    broker_documents(setup.directory)
    reported = setup.broker.step(float("-inf"))
    setup.clock += 4
    assert setup.broker.step(reported) == reported
    setup.clock += 1
    assert setup.broker.step(reported) == setup.clock
    assert len(setup.reports) == 2

    thread = threading.Thread(target=setup.broker.run, daemon=True)
    thread.start()
    setup.broker.request_stop()
    thread.join(5)
    assert not thread.is_alive()


def test_a_refused_generation_is_logged_once_until_its_reason_changes(
    setup: Setup, caplog: pytest.LogCaptureFixture
) -> None:
    broker_documents(setup.directory, commands={**COMMANDS_OFF, "expire_after_s": 5})
    with caplog.at_level(logging.ERROR, logger="vhd_data.broker"):
        for _ in range(3):
            setup.step()
        broker_documents(setup.directory, commands={**COMMANDS_OFF, "world_per_minute": 0})
        setup.step()

    assert len([r for r in caplog.records if "refused this generation" in r.message]) == 2


def http(url: str, method: str, body: bytes | None = None) -> tuple[int, Any]:
    request = urllib.request.Request(url, data=body, method=method)  # noqa: S310 - a test's own local server
    try:
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")


def test_a_world_issues_polls_and_reports_over_http_and_a_stranger_is_turned_away(
    setup: Setup, caplog: pytest.LogCaptureFixture
) -> None:
    player = "Steam_76561190000000901"
    on = {**COMMANDS_OFF, "enabled": True, "verbs": {"teleport": True}}
    broker_documents(setup.directory, commands=on)
    store = Memory({"Meadowfold": {player}})
    held = Broker(
        reader=Reader("broker", setup.directory, CONTRACTS),
        contracts=CONTRACTS,
        store=store,
        resolve=lambda name: {"127.0.0.1"} if name == "world-meadowfold-1a2b3c" else set(),
        clock=lambda: datetime(2026, 12, 1, 20, 0, tzinfo=UTC),
    )
    held.step(float("inf"))
    listening = server(held, ("127.0.0.1", 0))
    threading.Thread(target=listening.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{listening.server_address[1]}"
    try:
        body = {
            "contract": 1,
            "issuer": {"kind": "player", "player": player},
            "verb": "teleport",
            "player": player,
            "args": {"x": 1, "z": 2},
        }
        status, issued = http(f"{url}/issue", "POST", json.dumps(body).encode())
        assert status == 200
        key = issued["command"]["key"]
        status, polled = http(f"{url}/commands", "GET")
        assert (status, [c["key"] for c in polled["commands"]]) == (200, [key])
        outcome = json.dumps({"contract": 1, "key": key, "outcome": "ran"}).encode()
        assert http(f"{url}/outcome", "POST", outcome) == (204, None)
        assert http(f"{url}/nothing", "GET")[0] == 404
        # An empty body is read, refused as malformed, and audited.
        status, empty = http(f"{url}/issue", "POST", b"")
        assert (status, empty["refused"]["reason"]) == (200, "malformed")
        counts = held.rules.counts
        assert (counts.issued, counts.ran, counts.refused, counts.expired) == (1, 1, 1, 0)

        # The same address, no longer any world's: turned away, logged, and nothing audited.
        held.resolve = lambda name: set()
        rows = len(store.rows)
        with caplog.at_level(logging.WARNING, logger="vhd_data.broker"):
            assert http(f"{url}/issue", "POST", json.dumps(body).encode())[0] == 403
        assert len(store.rows) == rows
        assert any("no world's container" in record.message for record in caplog.records)
    finally:
        listening.shutdown()
        listening.server_close()


def world_broker(setup: Setup, store: Any, settings: dict[str, Any]) -> Broker:
    """A broker over store whose one world is this test's own address."""
    broker_documents(setup.directory, commands=settings)
    held = Broker(
        reader=Reader("broker", setup.directory, CONTRACTS),
        contracts=CONTRACTS,
        store=store,
        resolve=lambda name: {"127.0.0.1"} if name == "world-meadowfold-1a2b3c" else set(),
        clock=lambda: datetime(2026, 12, 1, 20, 0, tzinfo=UTC),
    )
    held.step(float("inf"))
    return held


def banner(player: str) -> bytes:
    issuer = {"kind": "player", "player": player}
    return json.dumps({"contract": 1, "issuer": issuer, "verb": "banner", "args": {"text": "Hi."}}).encode()


def test_requests_at_once_share_one_world_budget(setup: Setup) -> None:
    players = [f"Steam_7656119000000{n:04d}" for n in range(10)]
    on = {**COMMANDS_OFF, "enabled": True, "world_per_minute": 3, "player_per_minute": 3}
    held = world_broker(setup, Memory({"Meadowfold": set(players)}), on)
    answers: list[dict[str, Any]] = []

    def issue(player: str) -> None:
        answers.append(held.answer("POST", "/issue", "127.0.0.1", banner(player))[1])  # type: ignore[arg-type]

    threads = [threading.Thread(target=issue, args=(player,)) for player in players]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)

    assert sum(1 for answer in answers if "command" in answer) == 3
    assert {answer["refused"]["reason"] for answer in answers if "refused" in answer} == {"world-budget"}


def test_a_request_the_database_refuses_is_a_500_that_leaves_the_broker_running(setup: Setup) -> None:
    class Refusing(Memory):
        def add(self, row: Any) -> None:
            raise Fault("value too long")

    held = world_broker(setup, Refusing({"Meadowfold": {"Steam_76561190000000901"}}), {**COMMANDS_OFF, "enabled": True})
    held.state.set("running")

    status, answer = held.answer("POST", "/issue", "127.0.0.1", banner("Steam_76561190000000901"))

    assert status == 500
    assert answer == {"error": "the broker failed to keep the request"}
    assert held.state.get() == ("running", None)


class TimedOut:
    """A connection whose statement ran past its timeout, which records whether it was closed."""

    closed = False

    def __init__(self) -> None:
        self.close_called = False

    def execute(self, statement: bytes, args: object) -> Any:
        raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")

    def close(self) -> None:
        self.close_called = True


def test_a_connection_lost_to_a_timeout_is_closed_not_only_dropped() -> None:
    connections = [TimedOut(), TimedOut()]
    given = iter(connections)
    ledger = Ledger(lambda: next(given))  # type: ignore[arg-type]
    with pytest.raises(Unavailable):
        ledger.expire(datetime(2026, 12, 1, tzinfo=UTC))
    assert connections[0].close_called
