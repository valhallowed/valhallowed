"""The control plane's two listeners.

- Status (B1): runtimes and data-layer services POST their reports on the install network. It
  accepts status and nothing else, so a runtime, which faces players, can reach no operator
  action, and it takes a child's report only from that child's own container, so no child can
  speak for another.
  The sender check trusts source addresses, which holds while no child can forge one: every
  child runs without capabilities (render.LOCKED_DOWN), NET_RAW included.
- The control API (I0): GET /status, and two operator actions, GET /logs and POST /restore, on a
  Unix socket in a volume only the control plane and vhd mount, so no child and no network reaches
  it.
"""

import json
import logging
import socket
import socketserver
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Collection
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qsl, urlsplit

from vhd_control.daemon import ActionRefused, Daemon
from vhd_control.naming import child_id
from vhd_control.schemas import Schemas
from vhd_control.status import StatusBook

STATUS_SCHEMA = "contracts/game-runtime.status.schema.json"
SERVICE_STATUS_SCHEMA = "contracts/service.status.schema.json"
RESTORE_SCHEMA = "contracts/control.restore.schema.json"
LOGS_SCHEMA = "contracts/control.logs.schema.json"
# A query's numbers, at most this many digits: the contract bounds them far lower.
QUERY_DIGITS = 6
MAX_BODY = 16 * 1024
# A whole request, from connect to reply, gets this long.
TIMEOUT_S = 5
# Requests handled at once, and from one sender. A child sends one report every few seconds;
# more than this at once is turned away rather than given a thread each.
MAX_HANDLERS = 32
PER_SENDER = 4
# How often turned-away connections are logged, with their count since.
DROPS_LOGGED_EVERY_S = 60

Resolve = Callable[[str], set[str]]

_log = logging.getLogger(__name__)


def _resolve(name: str) -> set[str]:
    return {str(info[4][0]) for info in socket.getaddrinfo(name, None, proto=socket.IPPROTO_TCP)}


def _sent_from(name: str, address: str, resolve: Resolve) -> bool:
    """Whether address is the one Docker's DNS gives the Compose service name on the install
    network, asked on every report. A container Compose recreates gets a new address, and its
    old one can pass to another child's container, so none is remembered."""
    try:
        return address in resolve(name)
    except OSError:
        return False


class _Handler(BaseHTTPRequestHandler):
    timeout = TIMEOUT_S

    def setup(self) -> None:
        super().setup()
        # The socket's timeout bounds each read; this bounds the whole request, so a sender
        # trickling its request line, headers or body holds a thread no longer.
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

    def reply(self, code: HTTPStatus, document: object | None = None, ascii_only: bool = True) -> None:
        """ascii_only=False writes the text as UTF-8 rather than escaped, for a document that cannot
        hold a lone surrogate, as a log's lines, decoded with replacement, cannot."""
        body = b"" if document is None else json.dumps(document, ensure_ascii=ascii_only).encode()
        self.send_response(code)
        if document is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        _log.debug(format, *args)

    def not_found(self) -> None:
        """Answer 404 for a path this listener does not serve, once a body it would take is read:
        closing on unread data resets the connection, and the sender may then never see the answer."""
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = 0
        if 0 < length <= MAX_BODY:
            self.rfile.read(length)
        self.reply(HTTPStatus.NOT_FOUND)

    def read_json(self) -> object | None:
        """The request's JSON body, or None once it has replied why there is none."""
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self.reply(HTTPStatus.LENGTH_REQUIRED)
            return None
        if not 0 < length <= MAX_BODY:
            self.reply(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return None
        body = self.rfile.read(length)
        if len(body) < length:
            # The sender hung up, or the request ran out of time.
            return None
        try:
            document: object = json.loads(body)
        except ValueError:
            self.reply(HTTPStatus.BAD_REQUEST, {"error": "not JSON"})
            return None
        return document


class _StatusServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], handler: type[_Handler]) -> None:
        super().__init__(address, handler)
        self._lock = threading.Lock()
        self._slots = MAX_HANDLERS
        self._by_sender: Counter[str] = Counter()
        self._turned_away = 0
        self._logged_at = 0.0

    # Any: typeshed's request type is private to socketserver.
    def process_request(self, request: Any, client_address: Any) -> None:
        sender = str(client_address[0])
        with self._lock:
            admitted = self._slots > 0 and self._by_sender[sender] < PER_SENDER
            if admitted:
                self._slots -= 1
                self._by_sender[sender] += 1
            else:
                self._turn_away()
        if not admitted:
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release(sender)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(str(client_address[0]))

    def handle_error(self, request: Any, client_address: Any) -> None:
        error = sys.exc_info()[1]
        # A sender that hangs up or runs out of time is routine; anything else is a fault here.
        if isinstance(error, OSError):
            _log.debug("status request from %s ended: %s", client_address, error)
        else:
            _log.warning("status request from %s failed", client_address, exc_info=True)

    def _release(self, sender: str) -> None:
        with self._lock:
            self._slots += 1
            self._by_sender[sender] -= 1
            if self._by_sender[sender] <= 0:
                del self._by_sender[sender]

    def _turn_away(self) -> None:
        """Count a connection turned away, logging the count at most once a minute."""
        self._turned_away += 1
        now = time.monotonic()
        if now - self._logged_at >= DROPS_LOGGED_EVERY_S:
            _log.warning("turned away %d status connection(s): too many at once", self._turned_away)
            self._turned_away, self._logged_at = 0, now


def status_server(
    book: StatusBook,
    schemas: Schemas,
    worlds: Callable[[], Collection[str]],
    address: tuple[str, int],
    *,
    resolve: Resolve = _resolve,
) -> ThreadingHTTPServer:
    # Why each sender's reports were last dropped, so a runtime sending the same bad report every
    # few seconds is logged once, and again only when the reason changes or after a good report.
    dropping: dict[str, str] = {}
    lock = threading.Lock()

    def drop(sender: str, why: str) -> None:
        with lock:
            if dropping.get(sender) == why:
                return
            dropping[sender] = why
        _log.warning("dropped status reports from %s: %s", sender, why)

    class Handler(_Handler):
        def do_POST(self) -> None:
            if self.path != "/status":
                self.not_found()
                return
            document = self.read_json()
            if document is None:
                return
            sender = self.client_address[0]
            if isinstance(document, dict) and "service" in document:
                self.service_report(document, sender)
                return
            problem = schemas.problem(STATUS_SCHEMA, document)
            if problem is not None:
                # Observations fail soft: the report is dropped, and the runtime runs on.
                drop(sender, f"a report {problem}")
                self.reply(HTTPStatus.BAD_REQUEST, {"error": problem})
                return
            report = cast(dict[str, Any], document)
            # The world first: a name the install does not run never reaches Docker's DNS.
            world = report["world"]
            if world not in worlds():
                drop(sender, f"reports for {world}, which the install does not run")
                self.reply(HTTPStatus.FORBIDDEN, {"error": "the install runs no such world"})
                return
            if not _sent_from(child_id(world), sender, resolve):
                drop(sender, f"reports for {world}, from outside its container")
                self.reply(HTTPStatus.FORBIDDEN, {"error": "a world reports only from its own container"})
                return
            self.record(report, sender)

        def service_report(self, document: dict[str, Any], sender: str) -> None:
            problem = schemas.problem(SERVICE_STATUS_SCHEMA, document)
            if problem is not None:
                drop(sender, f"a service report {problem}")
                self.reply(HTTPStatus.BAD_REQUEST, {"error": problem})
                return
            # The contract names only the install's services, so the name is safe to resolve.
            if not _sent_from(document["service"], sender, resolve):
                drop(sender, f"reports for the {document['service']} service, from outside its container")
                self.reply(HTTPStatus.FORBIDDEN, {"error": "a service reports only from its own container"})
                return
            self.record(document, sender)

        def record(self, report: dict[str, Any], sender: str) -> None:
            with lock:
                dropping.pop(sender, None)
            book.record(report)
            self.reply(HTTPStatus.NO_CONTENT)

    return _StatusServer(address, Handler)


class _UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        error = sys.exc_info()[1]
        # A caller that hangs up or runs out of time is routine; anything else is a fault here.
        if isinstance(error, OSError):
            _log.debug("control request ended: %s", error)
        else:
            _log.warning("control request failed", exc_info=True)


def logs_request(query: str) -> dict[str, Any] | str:
    """GET /logs's query as the document contracts/control.logs.schema.json describes, or why it
    cannot be one. Each key comes once; lines is read as a whole number and control_plane as a
    boolean, and every other value is kept as text, so the contract judges it."""
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query), max_num_fields=8)
    except ValueError as error:
        return f"the query cannot be read: {error}"
    document: dict[str, Any] = {"contract": 1}
    seen: set[str] = set()
    for key, value in pairs:
        if key in seen:
            return f"the query gives {key} more than once"
        if key == "contract":
            return "the query names no contract: GET /logs's is version 1"
        seen.add(key)
        if key == "lines" and value.isascii() and value.isdigit() and len(value) <= QUERY_DIGITS:
            document[key] = int(value)
        elif key == "control_plane" and value in ("true", "false"):
            document[key] = value == "true"
        else:
            document[key] = value
    return document


def control_server(daemon: Daemon, path: Path) -> _UnixServer:
    class Handler(_Handler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if url.path == "/logs":
                self.logs(url.query)
                return
            if self.path != "/status":
                self.not_found()
                return
            status = daemon.status()
            if status is None:
                self.reply(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "no generation yet; run vhd apply"})
                return
            self.reply(HTTPStatus.OK, status)

        def logs(self, query: str) -> None:
            """An operator action: the query validated whole against its contract, then by the
            control plane against the install (G6)."""
            document = logs_request(query)
            problem = document if isinstance(document, str) else daemon.schemas.problem(LOGS_SCHEMA, document)
            if problem is not None:
                self.reply(HTTPStatus.BAD_REQUEST, {"error": problem})
                return
            try:
                lines = daemon.logs(cast(dict[str, Any], document))
            except ActionRefused as refused:
                self.reply(HTTPStatus(refused.status), {"error": str(refused)})
                return
            except OSError as error:
                # The volume is read-only here, so a log that cannot be read is the host's to fix.
                _log.warning("a log could not be read: %s", error)
                why = error.strerror or type(error).__name__
                self.reply(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"the log could not be read: {why}"})
                return
            # Escaped, a line's every other character would take six bytes.
            self.reply(HTTPStatus.OK, {"contract": 1, "lines": lines}, ascii_only=False)

        def do_POST(self) -> None:
            """An operator action: validated whole against its contract, then by the control plane
            against the install (G6). A refusal changes nothing (actions fail closed)."""
            if self.path != "/restore":
                self.not_found()
                return
            document = self.read_json()
            if document is None:
                return
            problem = daemon.schemas.problem(RESTORE_SCHEMA, document)
            if problem is not None:
                self.reply(HTTPStatus.BAD_REQUEST, {"error": problem})
                return
            request = cast(dict[str, str], document)
            try:
                kept = daemon.request_restore(request["world"], request["backup"])
            except ActionRefused as refused:
                self.reply(HTTPStatus(refused.status), {"error": str(refused)})
                return
            except Exception:
                # A fault, not a refusal: answer it all the same. It may come after the state was
                # replaced (syncing its directory), so the answer cannot say nothing changed; asking
                # again is safe, since the same backup gets the same restore.
                _log.exception("a restore of %s's backup %s failed", request["world"], request["backup"])
                why = "the control plane failed while taking the restore; vhd status shows whether it keeps one"
                self.reply(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": why})
                return
            reply = {"contract": 1, "id": kept.id, "world": request["world"], "backup": kept.backup}
            self.reply(HTTPStatus.ACCEPTED, reply)

    path.unlink(missing_ok=True)
    server = _UnixServer(str(path), Handler)
    path.chmod(0o600)
    return server
