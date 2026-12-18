"""The broker service (B3): the one service that creates commands, run as a child of its own (G14).

It reads its generation and secrets (B1), adopting a new generation in place, so a [commands]
change takes effect without a restart, and signs in to the database as its own role (B4),
reporting its status as every service does. It creates no command, and so runs with commands
off as with them on.
"""

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import psycopg

from vhd_data.documents import Documents, IncompleteDocuments, InvalidDocuments, Reader
from vhd_data.status import Reporter, ServiceStatus, State

SERVICE = "broker"
POLL_S = 1.0
# Waits between attempts to reach the database, doubling to the most.
RETRY_FIRST_S = 1.0
RETRY_MAX_S = 30.0

_log = logging.getLogger(__name__)


def _connect(documents: Documents) -> psycopg.Connection[Any]:
    database = documents.generation["database"]
    return psycopg.connect(
        host=database["host"],
        port=database["port"],
        dbname=database["name"],
        user=database["user"],
        password=documents.secrets["password"],
        connect_timeout=5,
    )


def _sign_in(documents: Documents) -> tuple[object, object]:
    """What the broker signs in to the database with."""
    return documents.generation["database"], documents.secrets["password"]


@dataclass
class Broker:
    reader: Reader
    connect: Callable[[Documents], psycopg.Connection[Any]] = _connect
    reporter: Reporter = field(default_factory=Reporter)
    now: Callable[[], float] = time.monotonic
    state: State = field(default_factory=State, init=False)
    _documents: Documents | None = field(default=None, init=False)
    # Why the newest generation was refused, so the refusal is logged once.
    _refused: str | None = field(default=None, init=False)
    _stop: threading.Event = field(default_factory=threading.Event, init=False)
    # When the broker next tries to sign in while it cannot, and how long it waits then.
    _retry_at: float = field(default=0.0, init=False)
    _wait: float = field(default=RETRY_FIRST_S, init=False)

    def request_stop(self, signum: int = 0, frame: object = None) -> None:
        self._stop.set()

    def run(self) -> int:
        """Hold the newest generation and report on it until asked to stop."""
        reported = float("-inf")
        while not self._stop.is_set():
            reported = self.step(reported)
            self._stop.wait(POLL_S)
        return 0

    def step(self, reported: float) -> float:
        """One pass: adopt a new generation, reach the database, and report once an interval has
        passed since reported, checking first that the database still takes the broker. Returns
        when it last reported."""
        self._adopt()
        documents = self._documents
        if documents is None:
            return reported
        due = self.now() - reported >= documents.generation["status_interval_s"]
        self._reach(documents, recheck=due)
        if not due:
            return reported
        self._report(documents)
        return self.now()

    @property
    def commands(self) -> dict[str, Any] | None:
        """The [commands] settings of the generation the broker holds, or None before its first."""
        return None if self._documents is None else self._documents.generation["commands"]

    def _adopt(self) -> None:
        """Take a new generation in place. New database settings or a new password sign in again."""
        try:
            documents = self.reader.read()
        except IncompleteDocuments:
            return
        except InvalidDocuments as error:
            # Logged once, until the reason changes: the reader reads a refused generation each pass.
            if str(error) != self._refused:
                _log.error("refused this generation: %s", error)
            self._refused = str(error)
            return
        self._refused = None
        if documents is None or documents == self._documents:
            return
        before = self._documents
        self._documents = documents
        _log.info("generation %d: commands %s", documents.number, _switched(documents.generation["commands"]))
        if before is None or _sign_in(before) != _sign_in(documents):
            self.state.set("starting", "waiting for the database")
            self._retry_at, self._wait = 0.0, RETRY_FIRST_S

    def _reach(self, documents: Documents, recheck: bool = False) -> None:
        """Until the broker signs in, try with a capped backoff: the database may start after it,
        or create its role only once it applies the broker's password. Once running, it signs in
        again only to recheck, and fails on a database it can no longer reach."""
        state, _ = self.state.get()
        if (state == "running" and not recheck) or (state != "running" and self.now() < self._retry_at):
            return
        try:
            with self.connect(documents) as connection:
                connection.execute("SELECT 1")
        except psycopg.Error as error:
            if state == "running":
                _log.warning("the database no longer takes the broker: %s", error)
            failing = state in ("running", "failing")
            self.state.set("failing" if failing else "starting", f"cannot reach the database: {error}")
            self._retry_at, self._wait = self.now() + self._wait, min(self._wait * 2, RETRY_MAX_S)
            return
        if state != "running":
            _log.info("signed in to the database")
            self.state.set("running")
            self._wait = RETRY_FIRST_S

    def _report(self, documents: Documents) -> None:
        state, reason = self.state.get()
        status: ServiceStatus = {"contract": 1, "generation": documents.number, "service": SERVICE, "state": state}
        if reason is not None and state != "running":
            status["reason"] = reason
        self.reporter.send(documents.generation["status_url"], status)


def _switched(commands: dict[str, Any]) -> str:
    """The [commands] settings as one log line."""
    if not commands["enabled"]:
        return "off"
    verbs = ", ".join(verb for verb, on in sorted(commands["verbs"].items()) if on) or "none"
    return (
        f"on, {commands['world_per_minute']}/min a world, {commands['player_per_minute']}/min a player, "
        f"expiring after {commands['expire_after_s']} s, verbs above the cosmetic switched on: {verbs}"
    )
