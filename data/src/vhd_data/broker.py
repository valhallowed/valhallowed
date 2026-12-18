"""The broker service (B3): the one service that creates commands, run as a child of its own (G14).

It reads its generation and secrets (B1), adopting a new generation in place, so a [commands]
change takes effect without a restart, and keeps every command in the database as its own role
(B4), so a restart loses none. Issuers ask it for commands; each world polls it for its own and
reports their outcomes. It knows a world by the request's source address, the one Docker's DNS
gives the world's Compose service, as intake does, and asks on every request.

| Request | Answer |
|---|---|
| POST /issue | 200 broker.issued: the command created, or the refusal, audited either way |
| GET /commands | 200 broker.commands: the world's due commands, oldest first, now handed |
| POST /outcome | 204, the outcome recorded; 400 for a report that breaks broker.outcome; 409 for a key |
| | not handed to this world |
| any, from no world's container | 403, logged, not audited |
| any, with no generation or no database | 503 |

The decisions are vhd_data.rules'; this module is their HTTP and their table.
"""

import contextlib
import json
import logging
import socket
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from vhd_data.documents import Documents, IncompleteDocuments, InvalidDocuments, Reader
from vhd_data.rules import Row, Rules, Store
from vhd_data.status import Reporter, ServiceStatus, State

SERVICE = "broker"
PORT = 9459
POLL_S = 1.0
# Waits between attempts to reach the database, doubling to the most.
RETRY_FIRST_S = 1.0
RETRY_MAX_S = 30.0
# A request's body, at most: an issue or an outcome is well under a kilobyte.
MAX_BODY = 16 * 1024
TIMEOUT_S = 5
# Requests handled at once; more are turned away rather than given a thread each.
MAX_HANDLERS = 16
# How often a turned-away or unknown sender is logged, with its count since.
REFUSED_LOGGED_EVERY_S = 60
# How long a statement may take, and how long after the database is lost the broker answers 503
# at once rather than signing in again for every request.
STATEMENT_TIMEOUT_MS = 2000
DOWN_FOR_S = 5.0

Resolve = Callable[[str], set[str]]

_log = logging.getLogger(__name__)


class Unavailable(Exception):
    """The database cannot take the request now."""


class Fault(Exception):
    """The database refused what the broker asked of it: a fault of the broker's, not the database
    being away, so it leaves the broker's state as it is."""


def _resolve(name: str) -> set[str]:
    return {str(info[4][0]) for info in socket.getaddrinfo(name, None, proto=socket.IPPROTO_TCP)}


def _connect(documents: Documents) -> psycopg.Connection[Any]:
    database = documents.generation["database"]
    return psycopg.connect(
        host=database["host"],
        port=database["port"],
        dbname=database["name"],
        user=database["user"],
        password=documents.secrets["password"],
        connect_timeout=5,
        autocommit=True,
        # A statement that hangs fails rather than holding the broker's lock.
        options=f"-c statement_timeout={STATEMENT_TIMEOUT_MS}",
    )


def _sign_in(documents: Documents) -> tuple[object, object]:
    """What the broker signs in to the database with."""
    return documents.generation["database"], documents.secrets["password"]


_COLUMNS = (
    "world, issuer, verb, player, args, key, reply, state, reason, detail, "
    "issued_at, expires_at, handed_at, finished_at"
)


class Ledger:
    """The command table (data/src/vhd_data/migrations/003_command.sql), as the rules' store. One
    connection, held under a lock, signed in again after the database drops it."""

    def __init__(
        self, connect: Callable[[], psycopg.Connection[Any]], now: Callable[[], float] = time.monotonic
    ) -> None:
        self._connect = connect
        self._now = now
        self._connection: psycopg.Connection[Any] | None = None
        self._lock = threading.Lock()
        # Until when the database counts as lost, so requests fail at once.
        self._down_until = float("-inf")

    def reset(self) -> None:
        """Sign in afresh at the next statement, as after new database settings or a new password."""
        with self._lock:
            if self._connection is not None:
                self._connection.close()
            self._connection = None
            self._down_until = float("-inf")

    def _run(self, statement: str, args: Sequence[object] = (), read: bool = False) -> list[tuple[Any, ...]]:
        """Run one statement. A read is tried once more on a new connection when the one held was
        lost, as after a database restart; a write is not, since it may have been made."""
        with self._lock:
            if self._now() < self._down_until:
                raise Unavailable("the database was lost a moment ago")
            for attempt in (1, 2):
                try:
                    if self._connection is None or self._connection.closed:
                        self._connection = self._connect()
                    cursor = self._connection.execute(statement.encode(), args)
                    return list(cursor.fetchall()) if cursor.description is not None else [(cursor.rowcount,)]
                except (psycopg.OperationalError, psycopg.InterfaceError) as error:
                    # Closed, not just dropped: a statement past its timeout leaves it open.
                    if self._connection is not None:
                        with contextlib.suppress(psycopg.Error):
                            self._connection.close()
                    self._connection = None
                    if read and attempt == 1:
                        continue
                    self._down_until = self._now() + DOWN_FOR_S
                    raise Unavailable(str(error)) from error
                except psycopg.Error as error:
                    raise Fault(str(error)) from error
            raise Unavailable("unreachable")

    def add(self, row: Row) -> None:
        self._run(
            f"INSERT INTO command ({_COLUMNS}, issuer_player) VALUES "  # noqa: S608 - fixed columns
            "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                row.world,
                None if row.issuer is None else Jsonb(row.issuer),
                row.verb,
                row.player,
                None if row.args is None else Jsonb(row.args),
                row.key,
                None if row.reply is None else Jsonb(row.reply),
                row.state,
                row.reason,
                row.detail,
                row.issued_at,
                row.expires_at,
                row.handed_at,
                row.finished_at,
                None if row.issuer is None else row.issuer.get("player"),
            ),
        )

    def requests_since(self, issuer_player: str, since: datetime) -> int:
        rows = self._run(
            "SELECT count(*) FROM command WHERE issuer_player = %s AND issued_at > %s",
            (issuer_player, since),
            read=True,
        )
        return int(rows[0][0])

    def created_since(self, world: str, since: datetime) -> int:
        rows = self._run(
            "SELECT count(*) FROM command WHERE world = %s AND key IS NOT NULL AND issued_at > %s",
            (world, since),
            read=True,
        )
        return int(rows[0][0])

    def present(self, world: str, player: str) -> bool:
        return bool(
            self._run("SELECT 1 FROM present_player WHERE world = %s AND player = %s", (world, player), read=True)
        )

    def expire(self, now: datetime) -> int:
        rows = self._run(
            "UPDATE command SET state = 'expired', reason = 'expired', finished_at = %s "
            "WHERE state = 'created' AND expires_at <= %s",
            (now, now),
        )
        return int(rows[0][0])

    def due(self, world: str, now: datetime, limit: int) -> list[Row]:
        found = self._run(
            f"SELECT {_COLUMNS} FROM command "  # noqa: S608 - fixed columns
            "WHERE world = %s AND state IN ('created', 'handed') AND expires_at > %s ORDER BY id LIMIT %s",
            (world, now, limit),
            read=True,
        )
        return [_row(values) for values in found]

    def hand(self, keys: Sequence[str], now: datetime) -> None:
        if keys:
            self._run(
                "UPDATE command SET state = 'handed', handed_at = coalesce(handed_at, %s) "
                "WHERE key = ANY(%s) AND state IN ('created', 'handed')",
                (now, list(keys)),
            )

    def find(self, key: str) -> Row | None:
        found = self._run(f"SELECT {_COLUMNS} FROM command WHERE key = %s", (key,), read=True)  # noqa: S608
        return _row(found[0]) if found else None

    def finish(self, key: str, state: str, reason: str | None, detail: str | None, now: datetime) -> None:
        self._run(
            "UPDATE command SET state = %s, reason = %s, detail = %s, finished_at = %s "
            "WHERE key = %s AND state = 'handed'",
            (state, reason, detail, now, key),
        )


def _row(values: tuple[Any, ...]) -> Row:
    names = [name.strip() for name in _COLUMNS.split(",")]
    return Row(**dict(zip(names, values, strict=True)))


def _now() -> datetime:
    """The broker's clock, to the second, as B3 writes times."""
    return datetime.now(UTC).replace(microsecond=0)


@dataclass
class Broker:
    reader: Reader
    contracts: Path = Path("/opt/vhd/contracts")
    connect: Callable[[Documents], psycopg.Connection[Any]] = _connect
    resolve: Resolve = _resolve
    reporter: Reporter = field(default_factory=Reporter)
    now: Callable[[], float] = time.monotonic
    clock: Callable[[], datetime] = _now
    # Where commands are kept: the database's command table unless a test gives another.
    store: Store | None = None
    state: State = field(default_factory=State, init=False)
    _documents: Documents | None = field(default=None, init=False)
    # Why the newest generation was refused, so the refusal is logged once.
    _refused: str | None = field(default=None, init=False)
    _stop: threading.Event = field(default_factory=threading.Event, init=False)
    # When the broker next tries to sign in while it cannot, and how long it waits then.
    _retry_at: float = field(default=0.0, init=False)
    _wait: float = field(default=RETRY_FIRST_S, init=False)
    # One request decided at a time: a budget and a rate are counts, read and written together.
    _deciding: threading.Lock = field(default_factory=threading.Lock, init=False)
    _strangers: int = field(default=0, init=False)
    _strangers_logged: float = field(default=float("-inf"), init=False)

    def __post_init__(self) -> None:
        self.ledger = Ledger(self._sign_in_now)
        self.rules = Rules(self.store or self.ledger, self.contracts)

    def request_stop(self, signum: int = 0, frame: object = None) -> None:
        self._stop.set()

    def run(self, server: ThreadingHTTPServer | None = None) -> int:
        """Serve requests and hold the newest generation, reporting on it, until asked to stop."""
        if server is not None:
            threading.Thread(target=server.serve_forever, daemon=True).start()
        reported = float("-inf")
        try:
            while not self._stop.is_set():
                reported = self.step(reported)
                self._stop.wait(POLL_S)
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()
        return 0

    def step(self, reported: float) -> float:
        """One pass: adopt a new generation, reach the database, record what expired, and report
        once an interval has passed since reported, checking first that the database still takes
        the broker. Returns when it last reported."""
        self._adopt()
        documents = self._documents
        if documents is None:
            return reported
        due = self.now() - reported >= documents.generation["status_interval_s"]
        self._reach(documents, recheck=due)
        if self.state.get()[0] == "running":
            self._sweep()
        if not due:
            return reported
        self._report(documents)
        return self.now()

    @property
    def commands(self) -> dict[str, Any] | None:
        """The [commands] settings of the generation the broker holds, or None before its first."""
        return None if self._documents is None else self._documents.generation["commands"]

    def answer(self, method: str, path: str, sender: str, body: bytes) -> tuple[int, dict[str, Any] | None]:
        """One request from sender: the HTTP status, and the document to answer with."""
        routes = {("POST", "/issue"), ("GET", "/commands"), ("POST", "/outcome")}
        if (method, path) not in routes:
            return HTTPStatus.NOT_FOUND, {"error": "the broker takes POST /issue, GET /commands and POST /outcome"}
        documents = self._documents
        if documents is None:
            return HTTPStatus.SERVICE_UNAVAILABLE, {"error": "the broker has no generation yet"}
        world = self._world_of(sender, documents.generation["worlds"])
        if world is None:
            self._stranger(sender)
            return HTTPStatus.FORBIDDEN, {"error": "the broker answers only a world's own container"}
        commands = documents.generation["commands"]
        decide: dict[str, Callable[[datetime], tuple[int, dict[str, Any] | None]]] = {
            "/issue": lambda now: (HTTPStatus.OK, self.rules.issue(world, body, commands, now)),
            "/commands": lambda now: (HTTPStatus.OK, self.rules.poll(world, now)),
            "/outcome": lambda now: self.rules.outcome(world, body, now),
        }
        try:
            with self._deciding:
                return decide[path](self.clock())
        except Unavailable as error:
            if self.state.get()[0] == "running":
                _log.warning("the database is unavailable: %s", error)
            self.state.set("failing", f"cannot reach the database: {error}")
            return HTTPStatus.SERVICE_UNAVAILABLE, {"error": "the database is unavailable"}
        except Fault as error:
            _log.error("the database refused a %s from %s: %s", path, world, error)
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "the broker failed to keep the request"}

    def _world_of(self, sender: str, worlds: dict[str, str]) -> str | None:
        """The world whose container has the sender's address. A world the generation no longer
        runs, or a name Docker's DNS does not know, matches nothing."""
        for service, world in sorted(worlds.items()):
            try:
                if sender in self.resolve(service):
                    return world
            except OSError:
                continue
        return None

    def _stranger(self, sender: str) -> None:
        """Log a request from no world's container, at most once a minute with the count since."""
        self._strangers += 1
        if self.now() - self._strangers_logged >= REFUSED_LOGGED_EVERY_S:
            _log.warning("refused %d request(s) from no world's container, the last from %s", self._strangers, sender)
            self._strangers, self._strangers_logged = 0, self.now()

    def _sweep(self) -> None:
        try:
            with self._deciding:
                self.rules.sweep(self.clock())
        except Unavailable as error:
            self.state.set("failing", f"cannot reach the database: {error}")
        except Fault as error:
            _log.error("the database refused the expiry sweep: %s", error)

    def _sign_in_now(self) -> psycopg.Connection[Any]:
        documents = self._documents
        if documents is None:
            raise psycopg.OperationalError("the broker has no generation yet")
        return self.connect(documents)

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
            self.ledger.reset()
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
        counts = self.rules.counts
        status: ServiceStatus = {
            "contract": 1,
            "generation": documents.number,
            "service": SERVICE,
            "state": state,
            "issued": counts.issued,
            "ran": counts.ran,
            "refused": counts.refused,
            "expired": counts.expired,
        }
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


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler]) -> None:
        super().__init__(address, handler)
        self._slots = threading.BoundedSemaphore(MAX_HANDLERS)

    # Any: typeshed's request type is private to socketserver.
    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        # A sender that hangs up or runs out of time is routine.
        _log.debug("a request from %s ended early", client_address)


def server(broker: Broker, address: tuple[str, int]) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        timeout = TIMEOUT_S

        def setup(self) -> None:
            super().setup()
            # The socket's timeout bounds each read; this bounds the whole request.
            self._deadline = threading.Timer(TIMEOUT_S, self._expire)
            self._deadline.start()

        def finish(self) -> None:
            self._deadline.cancel()
            super().finish()

        def _expire(self) -> None:
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        def log_message(self, format: str, *args: object) -> None:
            _log.debug(format, *args)

        def reply(self, code: int, document: dict[str, Any] | None) -> None:
            body = b"" if document is None else json.dumps(document).encode()
            self.send_response(code)
            if document is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self.reply(*broker.answer("GET", self.path, self.client_address[0], b""))

        def do_POST(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self.reply(HTTPStatus.LENGTH_REQUIRED, {"error": "Content-Length is required"})
                return
            # An empty body is read, and refused as malformed, so it is audited.
            if not 0 <= length <= MAX_BODY:
                self.reply(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": f"a request is at most {MAX_BODY} bytes"})
                return
            body = self.rfile.read(length)
            if len(body) < length:
                return
            self.reply(*broker.answer("POST", self.path, self.client_address[0], body))

    return _Server(address, Handler)
