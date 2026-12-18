import json
import logging
import threading
from pathlib import Path
from typing import Any

import psycopg
import pytest

from vhd_data.broker import Broker
from vhd_data.documents import Reader
from vhd_data.test_documents import CONTRACTS, DATABASE, PASSWORD, STATUS_URL, write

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
    assert report == {"contract": 1, "generation": 1, "service": "broker", "state": "running"}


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
