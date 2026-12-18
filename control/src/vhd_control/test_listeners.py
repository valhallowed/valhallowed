import http.client
import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from vhd_control import client, layout, listeners
from vhd_control.daemon import ActionRefused
from vhd_control.listeners import MAX_BODY, control_server, status_server
from vhd_control.naming import child_id
from vhd_control.status import StatusBook
from vhd_control.store import Handed
from vhd_control.test_daemon import BACKUP, PASSWORD, SCHEMAS, Install, reports

REPORT = {"contract": 1, "generation": 1, "world": "Meadowfold", "state": "running", "objects": 10, "players": 2}


class Resolver:
    """Docker's DNS, as the control plane sees it: Meadowfold's container is this test."""

    def __init__(self) -> None:
        self.addresses = {child_id("Meadowfold"): {"127.0.0.1"}, child_id("Ashwake"): {"192.0.2.10"}}

    def __call__(self, name: str) -> set[str]:
        if name not in self.addresses:
            raise OSError(f"no such service: {name}")
        return self.addresses[name]


WORLDS = frozenset({"Meadowfold", "Ashwake"})


class Listener:
    def __init__(self, resolver: Resolver) -> None:
        self.book = StatusBook()
        self.server = status_server(self.book, SCHEMAS, lambda: WORLDS, ("127.0.0.1", 0), resolve=resolver)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/status"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def status_url() -> Iterator[tuple[str, StatusBook]]:
    listener = Listener(Resolver())
    try:
        yield listener.url, listener.book
    finally:
        listener.close()


def post(url: str, body: bytes) -> int:
    """The status code, or 0 when the server closed the connection unanswered."""
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")  # noqa: S310 - a local test server
    try:
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
            return int(response.status)
    except urllib.error.HTTPError as error:
        return error.code
    except (urllib.error.URLError, ConnectionError):
        return 0


def test_a_valid_report_is_recorded(status_url: tuple[str, StatusBook]) -> None:
    url, book = status_url
    assert post(url, json.dumps(REPORT).encode()) == 204
    view = book.view("Meadowfold")
    assert view.report == REPORT


SERVICE_REPORT = {"contract": 1, "generation": 1, "service": "intake", "state": "running", "accepted": 3, "dropped": 0}


def service_report(service: str) -> dict[str, Any]:
    """A running report from service, with intake's counts where it is intake."""
    report: dict[str, Any] = {"contract": 1, "generation": 1, "service": service, "state": "running"}
    return {**report, "accepted": 3, "dropped": 0} if service == "intake" else report


@pytest.mark.parametrize("service", layout.SERVICES)
def test_a_service_report_is_recorded_only_from_its_own_container(
    status_url: tuple[str, StatusBook], service: str
) -> None:
    url, book = status_url
    # The resolver gives the service no address of this test's: another container claims its name.
    assert post(url, json.dumps(service_report(service)).encode()) == 403
    assert book.service(service).report is None


def test_a_service_report_that_breaks_its_contract_is_dropped(status_url: tuple[str, StatusBook]) -> None:
    url, book = status_url
    assert post(url, json.dumps({**SERVICE_REPORT, "service": "chat-relay"}).encode()) == 400
    assert post(url, json.dumps({**SERVICE_REPORT, "world": "Meadowfold"}).encode()) == 400
    assert book.view("Meadowfold").report is None


@pytest.mark.parametrize("service", layout.SERVICES)
def test_a_service_report_from_its_container_is_recorded(service: str) -> None:
    resolver = Resolver()
    resolver.addresses[service] = {"127.0.0.1"}
    listener = Listener(resolver)
    try:
        assert post(listener.url, json.dumps(service_report(service)).encode()) == 204
        assert listener.book.service(service).report == service_report(service)
        assert listener.book.view("Meadowfold").report is None
    finally:
        listener.close()


def test_a_report_that_breaks_the_contract_is_dropped(status_url: tuple[str, StatusBook]) -> None:
    url, book = status_url
    assert post(url, json.dumps({**REPORT, "state": "healthy"}).encode()) == 400
    assert post(url, b"{") == 400
    assert book.view("Meadowfold").report is None


def test_a_runtime_cannot_report_for_another_world(status_url: tuple[str, StatusBook]) -> None:
    url, book = status_url
    spoof = {**REPORT, "world": "Ashwake", "players": 0}
    assert post(url, json.dumps(spoof).encode()) == 403
    assert post(url, json.dumps({**REPORT, "world": "Elsewhere"}).encode()) == 403
    assert book.view("Ashwake").report is None


def test_a_report_follows_a_container_docker_recreated() -> None:
    resolver = Resolver()
    listener = Listener(resolver)
    try:
        assert post(listener.url, json.dumps(REPORT).encode()) == 204
        resolver.addresses[child_id("Meadowfold")] = {"192.0.2.20"}
        assert post(listener.url, json.dumps(REPORT).encode()) == 403
    finally:
        listener.close()


def test_a_world_the_install_does_not_run_never_reaches_dns() -> None:
    resolver = Resolver()
    asked: list[str] = []

    class Asking(Resolver):
        def __call__(self, name: str) -> set[str]:
            asked.append(name)
            return resolver(name)

    listener = Listener(Asking())
    try:
        assert post(listener.url, json.dumps({**REPORT, "world": "Elsewhere"}).encode()) == 403
    finally:
        listener.close()
    assert asked == []


def test_reports_beyond_the_handler_limit_are_turned_away(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listeners, "MAX_HANDLERS", 1)
    listener = Listener(Resolver())
    port = listener.server.server_address[1]
    try:
        with socket.create_connection(("127.0.0.1", port)) as idle:
            idle.sendall(b"POST /status HTTP/1.1\r\n")
            assert post(listener.url, json.dumps(REPORT).encode()) == 0
        # The idle connection's thread frees its slot once it sees the close.
        codes = []
        for _ in range(50):
            codes.append(post(listener.url, json.dumps(REPORT).encode()))
            if codes[-1] == 204:
                break
            time.sleep(0.05)
        assert codes[-1] == 204
    finally:
        listener.close()


def test_an_oversized_report_is_refused_unread(status_url: tuple[str, StatusBook]) -> None:
    url, _ = status_url
    assert post(url, b" " * (MAX_BODY + 1)) == 413


def test_the_status_listener_takes_status_and_nothing_else(status_url: tuple[str, StatusBook]) -> None:
    url, _ = status_url
    assert post(url.replace("/status", "/generation"), json.dumps(REPORT).encode()) == 404


def test_the_control_api_serves_status_over_its_socket(tmp_path: Path) -> None:
    install = Install(tmp_path)
    install.players("Meadowfold", 2)
    manifest = (install.folder / "manifest.toml").read_text()
    install.write(manifest, PASSWORD)
    install.daemon.step()
    socket_path = tmp_path / "control.sock"
    server = control_server(install.daemon, socket_path)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        document = client.status(socket_path, SCHEMAS)
    finally:
        server.shutdown()
        server.server_close()

    assert SCHEMAS.problem("contracts/control.status.schema.json", document) is None
    meadowfold = document["worlds"]["Meadowfold"]
    assert meadowfold["pending"] == {"generation": 2, "waits_for": "an empty world"}
    assert meadowfold["report"]["players"] == 2
    assert document["worlds"]["Ashwake"]["state"] == "unknown"
    assert socket_path.stat().st_mode & 0o777 == 0o600


def test_the_client_refuses_a_status_that_breaks_its_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install = Install(tmp_path)
    broken = {"generation": 1, "worlds": {"Meadowfold": {"state": "fine"}}}
    monkeypatch.setattr(install.daemon, "status", lambda: broken)
    socket_path = tmp_path / "control.sock"
    server = control_server(install.daemon, socket_path)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(client.Unreachable, match="breaks its contract"):
            client.status(socket_path, SCHEMAS)
    finally:
        server.shutdown()
        server.server_close()


def test_the_client_says_when_the_control_plane_is_not_running(tmp_path: Path) -> None:
    with pytest.raises(client.Unreachable, match="does not answer"):
        client.status(tmp_path / "control.sock", SCHEMAS)


def test_a_sender_that_trickles_its_request_is_cut_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listeners, "TIMEOUT_S", 0.5)
    listener = Listener(Resolver())
    try:
        with socket.create_connection(("127.0.0.1", listener.server.server_address[1])) as slow:
            slow.settimeout(5)
            started = time.monotonic()
            try:
                for byte in b"POST /status HTTP/1.1\r\nHost: x\r\n":
                    slow.sendall(bytes([byte]))
                    time.sleep(0.1)
                closed = slow.recv(1024) == b""
            except (BrokenPipeError, ConnectionResetError):
                closed = True
            assert closed
            assert time.monotonic() - started < 3
    finally:
        listener.close()


def test_one_sender_cannot_take_every_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(listeners, "PER_SENDER", 1)
    listener = Listener(Resolver())
    try:
        with socket.create_connection(("127.0.0.1", listener.server.server_address[1])) as idle:
            idle.sendall(b"POST /status HTTP/1.1\r\n")
            assert post(listener.url, json.dumps(REPORT).encode()) == 0
    finally:
        listener.close()


def test_a_fault_in_handling_a_report_is_logged_as_one(caplog: pytest.LogCaptureFixture) -> None:
    listener = Listener(Resolver())

    def broken(report: dict[str, object]) -> None:
        raise KeyError("world")

    listener.book.record = broken  # type: ignore[method-assign]
    try:
        with caplog.at_level(logging.WARNING):
            post(listener.url, json.dumps(REPORT).encode())
            for _ in range(50):
                if any("failed" in r.message for r in caplog.records):
                    break
                time.sleep(0.02)
    finally:
        listener.close()
    assert any(r.levelno == logging.WARNING and "failed" in r.message for r in caplog.records)


class Control:
    """The control API on a Unix socket, over an install."""

    def __init__(self, install: Install, path: Path) -> None:
        self.install = install
        self.path = path
        self.server = control_server(install.daemon, path)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def post(self, body: bytes, target: str = "/restore") -> tuple[int, dict[str, Any]]:
        connection = client._UnixConnection(self.path)
        try:
            connection.request("POST", target, body, {"Content-Type": "application/json"})
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b"{}")
        finally:
            connection.close()

    def restore(self, **fields: object) -> tuple[int, dict[str, Any]]:
        request = {"contract": 1, "world": "Meadowfold", "backup": BACKUP, **fields}
        return self.post(json.dumps(request).encode())

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def control(tmp_path: Path) -> Iterator[Control]:
    running = Control(Install(tmp_path), tmp_path / "control.sock")
    try:
        yield running
    finally:
        running.close()


def test_a_restore_is_taken_with_a_reply_that_keeps_its_contract(control: Control) -> None:
    reports(control.install)
    status, reply = control.restore()
    assert status == http.client.ACCEPTED
    assert SCHEMAS.problem("contracts/control.restore-reply.schema.json", reply) is None
    assert (reply["world"], reply["backup"]) == ("Meadowfold", BACKUP)
    assert control.install.store.load().restores[child_id("Meadowfold")].id == reply["id"]


@pytest.mark.parametrize(
    "request_body",
    [
        b"{",
        json.dumps({"contract": 1, "world": "Meadowfold", "backup": "last night"}).encode(),
        json.dumps({"contract": 1, "world": "Meadowfold"}).encode(),
        json.dumps({"contract": 1, "world": "Meadowfold", "backup": BACKUP, "force": True}).encode(),
        json.dumps({"contract": 2, "world": "Meadowfold", "backup": BACKUP}).encode(),
    ],
)
def test_a_restore_that_breaks_its_contract_is_refused_and_changes_nothing(
    control: Control, request_body: bytes
) -> None:
    reports(control.install)
    status, reply = control.post(request_body)
    assert status == http.client.BAD_REQUEST
    assert reply["error"]
    assert control.install.store.load().restores == {}


def test_an_oversized_restore_is_refused_unread(control: Control) -> None:
    status, _ = control.post(b" " * (MAX_BODY + 1))
    assert status == http.client.REQUEST_ENTITY_TOO_LARGE


def test_the_control_api_posts_to_restore_and_nothing_else(control: Control) -> None:
    body = json.dumps({"contract": 1, "world": "Meadowfold", "backup": BACKUP}).encode()
    status, _ = control.post(body, "/status")
    assert status == http.client.NOT_FOUND


def test_a_post_to_another_path_is_answered_once_its_body_is_read(control: Control) -> None:
    # Answered and closed before the body arrives, the connection resets, and the sender may see a
    # broken pipe in place of the 404.
    body = json.dumps({"contract": 1, "world": "Meadowfold", "backup": BACKUP}).encode()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sender:
        sender.connect(str(control.path))
        sender.settimeout(0.2)
        sender.sendall(f"POST /status HTTP/1.1\r\nHost: vhd\r\nContent-Length: {len(body)}\r\n\r\n".encode())
        with pytest.raises(TimeoutError):
            sender.recv(1)
        sender.settimeout(5)
        sender.sendall(body)
        assert sender.recv(64).startswith(b"HTTP/1.0 404")


@pytest.mark.parametrize("status", [404, 409, 503])
def test_what_the_daemon_refuses_a_restore_for_reaches_the_caller_as_it_said_it(
    control: Control, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    def refuse(world: str, backup: str) -> None:
        raise ActionRefused(status, f"refused with {status}")

    monkeypatch.setattr(control.install.daemon, "request_restore", refuse)
    assert control.restore() == (status, {"error": f"refused with {status}"})


def test_a_restore_for_a_world_the_install_does_not_run_is_a_404(control: Control) -> None:
    status, reply = control.restore(world="Hollowmere")
    assert status == http.client.NOT_FOUND
    assert "Hollowmere" in reply["error"]


def test_a_restore_for_a_backup_the_runtime_has_not_reported_is_a_409(control: Control) -> None:
    reports(control.install)
    status, reply = control.restore(backup="20261101T000000Z")
    assert status == http.client.CONFLICT
    assert reply["error"]


def test_a_fault_taking_a_restore_is_answered_and_logged(
    control: Control, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(world: str, backup: str) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(control.install.daemon, "request_restore", fail)
    with caplog.at_level(logging.ERROR, logger="vhd_control.listeners"):
        status, reply = control.restore()
    assert status == http.client.INTERNAL_SERVER_ERROR
    assert "vhd status shows whether it keeps one" in reply["error"]
    assert any(record.exc_info for record in caplog.records)
    assert control.install.store.load().restores == {}


@pytest.fixture
def logged(control: Control, tmp_path: Path) -> Control:
    """The control API over an install whose children and control plane have each written a log."""
    daemon = control.install.daemon
    daemon.logs_root = tmp_path / "install-logs"
    daemon.control_log = tmp_path / "control-plane.log"
    for name in (child_id("Meadowfold"), "intake"):
        (daemon.logs_root / name).mkdir(parents=True)
        (daemon.logs_root / name / "child.log").write_text(f"{name} 1\n{name} 2\n{name} 3\n")
    daemon.control_log.write_text("control 1\ncontrol 2\n")
    return control


def get(control: Control, target: str) -> tuple[int, dict[str, Any]]:
    connection = client._UnixConnection(control.path)
    try:
        connection.request("GET", target)
        response = connection.getresponse()
        return response.status, json.loads(response.read() or b"{}")
    finally:
        connection.close()


def test_a_worlds_newest_lines_are_served_in_a_reply_that_keeps_its_contract(logged: Control) -> None:
    status, reply = get(logged, "/logs?world=Meadowfold&lines=2")

    assert status == http.client.OK
    assert SCHEMAS.problem("contracts/control.logs-reply.schema.json", reply) is None
    assert reply["lines"] == [f"{child_id('Meadowfold')} 2", f"{child_id('Meadowfold')} 3"]


def test_vhds_client_reads_a_services_log_and_the_control_planes(logged: Control) -> None:
    assert client.logs(logged.path, SCHEMAS, {"service": "intake"}, 1) == ["intake 3"]
    assert client.logs(logged.path, SCHEMAS, {"control_plane": True}, 5) == ["control 1", "control 2"]


def test_a_child_with_no_log_yet_has_no_lines(logged: Control) -> None:
    assert client.logs(logged.path, SCHEMAS, {"world": "Ashwake"}, 10) == []
    assert client.logs(logged.path, SCHEMAS, {"service": "database"}, 10) == []
    assert client.logs(logged.path, SCHEMAS, {"service": "broker"}, 10) == []


@pytest.mark.parametrize(
    "target",
    [
        "/logs?world=Meadowfold&lines=1001",
        "/logs?world=Meadowfold&lines=0",
        "/logs?world=Meadowfold&lines=ten",
        "/logs?world=Meadowfold",
        "/logs?lines=10",
        "/logs?world=Meadowfold&service=intake&lines=10",
        "/logs?world=Meadowfold&world=Ashwake&lines=10",
        "/logs?service=chat-relay&lines=10",
        "/logs?control_plane=yes&lines=10",
        "/logs?world=..%2Fintake&lines=10",
        "/logs?world=Meadowfold&lines=10&follow=true",
        "/logs",
    ],
)
def test_a_query_that_breaks_the_contract_is_refused(logged: Control, target: str) -> None:
    status, reply = get(logged, target)

    assert status == http.client.BAD_REQUEST
    assert reply["error"]


def test_a_world_the_install_does_not_run_is_a_404_the_client_says_why(logged: Control) -> None:
    status, _ = get(logged, "/logs?world=Elsewhere&lines=10")
    assert status == http.client.NOT_FOUND
    with pytest.raises(client.Refused, match="runs no world Elsewhere"):
        client.logs(logged.path, SCHEMAS, {"world": "Elsewhere"}, 10)


def test_a_service_the_install_does_not_run_is_a_404(logged: Control, monkeypatch: pytest.MonkeyPatch) -> None:
    # A state a release before the data layer left: its generation names no service.
    state = logged.install.store.load()
    assert state.generation is not None
    state.generation = replace(state.generation, services={})
    monkeypatch.setattr(logged.install.daemon.store, "load", lambda: state)

    status, reply = get(logged, "/logs?service=intake&lines=10")
    assert status == http.client.NOT_FOUND
    assert reply["error"] == "the install runs no service intake"


def test_before_the_first_generation_only_the_control_planes_log_is_served(logged: Control) -> None:
    for path in logged.install.volume.iterdir():
        if path.is_file() and not path.name.startswith("."):
            path.unlink()

    assert get(logged, "/logs?world=Meadowfold&lines=10")[0] == http.client.SERVICE_UNAVAILABLE
    assert client.logs(logged.path, SCHEMAS, {"control_plane": True}, 1) == ["control 2"]


def test_the_query_is_read_as_the_contracts_document() -> None:
    read = listeners.logs_request("world=Mead%20owfold&lines=20")
    assert read == {"contract": 1, "world": "Mead owfold", "lines": 20}
    assert listeners.logs_request("control_plane=true&lines=1") == {"contract": 1, "control_plane": True, "lines": 1}
    assert listeners.logs_request("lines=1234567") == {"contract": 1, "lines": "1234567"}
    assert listeners.logs_request("lines=1&lines=2") == "the query gives lines more than once"
    assert listeners.logs_request("contract=1&lines=1") == "the query names no contract: GET /logs's is version 1"
    assert listeners.logs_request("lines=%EF%BC%91") == {"contract": 1, "lines": "\uff11"}
    assert listeners.logs_request("lines=+5") == {"contract": 1, "lines": " 5"}
    assert isinstance(listeners.logs_request("world"), str)


def test_a_world_the_manifest_dropped_keeps_its_log_until_vhd_apply_removes_it(
    logged: Control, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = logged.install.store.load()
    assert state.generation is not None
    cid = child_id("Meadowfold")
    state.handed = {cid: Handed(1, state.generation.children[cid])}
    state.generation = replace(state.generation, children={})
    monkeypatch.setattr(logged.install.daemon.store, "load", lambda: state)

    assert client.logs(logged.path, SCHEMAS, {"world": "Meadowfold"}, 1) == [f"{cid} 3"]


def test_a_log_that_cannot_be_read_is_a_500_that_says_why(logged: Control) -> None:
    folder = logged.install.daemon.logs_root / "intake"
    (folder / "child.log").unlink()
    (folder / "child.log").mkdir()

    status, reply = get(logged, "/logs?service=intake&lines=1")
    assert status == http.client.INTERNAL_SERVER_ERROR
    assert reply["error"] == "the log could not be read: Is a directory"


def test_a_line_that_is_not_ascii_is_sent_as_utf_8(logged: Control) -> None:
    (logged.install.daemon.logs_root / "intake" / "child.log").write_text("Hugin sagði: ᚺ\n")

    connection = client._UnixConnection(logged.path)
    try:
        connection.request("GET", "/logs?service=intake&lines=1")
        body = connection.getresponse().read()
    finally:
        connection.close()
    assert "Hugin sagði: ᚺ".encode() in body
