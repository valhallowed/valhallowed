"""What intake and the broker share as HTTP services on the install network: a server that turns
away requests past a bound rather than giving each a thread, a handler that bounds each request's
time, and how a sender is known as a world's own container."""

import json
import logging
import socket
import threading
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

from vhd_data.documents import Documents

TIMEOUT_S = 5
# Requests handled at once. A world sends one every few seconds; more than this at once are
# turned away rather than given a thread each.
MAX_HANDLERS = 16

Resolve = Callable[[str], set[str]]


def resolve(name: str) -> set[str]:
    """The addresses Docker's DNS gives a Compose service, asked on every request, since a
    recreated container's old address can pass to another."""
    return {str(info[4][0]) for info in socket.getaddrinfo(name, None, proto=socket.IPPROTO_TCP)}


def world_of(sender: str, worlds: Mapping[str, str], resolve: Resolve) -> str | None:
    """The world whose container has the sender's address. A world the generation no longer
    runs, or a name Docker's DNS does not know, matches nothing."""
    for service, world in sorted(worlds.items()):
        try:
            if sender in resolve(service):
                return world
        except OSError:
            continue
    return None


def sign_in(documents: Documents) -> tuple[object, object]:
    """What a service signs in to the database with: a change to either signs in again."""
    return documents.generation["database"], documents.secrets["password"]


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler], log: logging.Logger) -> None:
        super().__init__(address, handler)
        self._slots = threading.BoundedSemaphore(MAX_HANDLERS)
        self.log = log

    # Any: typeshed's request type is private to socketserver.
    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            # Turned away: the sender drops what it sent, or asks again.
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
        self.log.debug("a request from %s ended early", client_address)


class Handler(BaseHTTPRequestHandler):
    """A request bounded in time as a whole, answered in JSON or with no body."""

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
        cast(Server, self.server).log.debug(format, *args)

    def reply(self, code: int, document: Mapping[str, Any] | None) -> None:
        body = b"" if document is None else json.dumps(document).encode()
        self.send_response(code)
        if document is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
