import io
import logging
import signal
import stat
import threading
import time
from collections.abc import Callable, Iterator
from logging.handlers import QueueListener, RotatingFileHandler
from pathlib import Path

import pytest

from vhd_data import __main__ as entry
from vhd_data import broker, database, filelog, intake

FORMAT = "vhd-intake %(levelname)s %(message)s"


def eventually(check: Callable[[], bool]) -> bool:
    """Whether check holds within a few seconds: the file is written on a thread of its own."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            if check():
                return True
        except FileNotFoundError:
            pass
        time.sleep(0.01)
    return False


@pytest.fixture
def logger() -> Iterator[logging.Logger]:
    """A logger of its own that never reaches the root, so a test's handlers are the only ones."""
    named = logging.getLogger("vhd-test-filelog")
    named.setLevel(logging.INFO)
    named.propagate = False
    yield named
    for handler in list(named.handlers):
        named.removeHandler(handler)
        handler.close()


def test_a_line_is_one_event_and_the_file_is_readable_by_every_user(tmp_path: Path, logger: logging.Logger) -> None:
    path = tmp_path / "child.log"
    listener = filelog.attach(path, logger, FORMAT)
    assert listener is not None

    try:
        raise RuntimeError("first line\nsecond line")
    except RuntimeError:
        logger.exception("a pass failed")
    logger.info("settings read")
    listener.stop()

    lines = path.read_text().splitlines()
    assert "vhd-intake ERROR a pass failed\\nTraceback (most recent call last):\\n" in lines[0]
    assert "RuntimeError: first line\\nsecond line" in lines[0]
    assert lines[1].endswith("vhd-intake INFO settings read")
    assert len(lines) == 2
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_a_log_file_rotates_at_its_bound_and_keeps_one_before_it(
    tmp_path: Path, logger: logging.Logger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(filelog, "LOG_FILE_MAX_BYTES", 1000)
    path = tmp_path / "child.log"
    listener = filelog.attach(path, logger, FORMAT)
    assert listener is not None

    for number in range(100):
        logger.info("event %03d %s", number, "x" * 40)
    listener.stop()

    assert sorted(p.name for p in tmp_path.iterdir()) == ["child.log", "child.log.1"]
    assert path.stat().st_size <= 1000
    assert (tmp_path / "child.log.1").stat().st_size <= 1000
    assert "event 099" in path.read_text()
    assert stat.S_IMODE((tmp_path / "child.log.1").stat().st_mode) == 0o644


def test_a_file_that_cannot_be_written_leaves_logging_to_docker(tmp_path: Path, logger: logging.Logger) -> None:
    docker = io.StringIO()
    logger.addHandler(logging.StreamHandler(docker))

    assert filelog.attach(tmp_path / "missing" / "child.log", logger, FORMAT) is None
    logger.info("still running")

    assert "cannot be written" in docker.getvalue()
    assert "logging to Docker only" in docker.getvalue()
    assert docker.getvalue().endswith("still running\n")
    assert not any(isinstance(h, RotatingFileHandler) for h in logger.handlers)


def test_a_stalled_file_never_holds_up_the_logger_and_the_drops_are_counted_and_reported(
    logger: logging.Logger, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    written: list[str] = []

    class Stalled(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            release.wait(10)
            written.append(record.getMessage())

    monkeypatch.setattr(filelog, "DROP_REPORT_S", 0)
    listener = filelog.start(Stalled(), logger, capacity=5)
    began = time.monotonic()
    for number in range(100):
        logger.info("line %d", number)

    assert time.monotonic() - began < 2
    release.set()
    assert eventually(lambda: any("log lines dropped" in line for line in written) or len(written) > 5)
    logger.info("after")
    assert eventually(lambda: any("log lines dropped" in line for line in written))
    listener.stop()
    assert sum(int(line.split()[0]) for line in written if line.endswith("log lines dropped")) >= 90


class _Broken:
    def write(self, text: str) -> None:
        raise OSError("disk gone")

    def flush(self) -> None:
        raise OSError("disk gone")

    def close(self) -> None:
        pass


def test_a_file_that_fails_to_write_warns_once_to_standard_error(
    tmp_path: Path, logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    listener = filelog.attach(tmp_path / "out.log", logger, FORMAT)
    assert listener is not None
    handler = listener.handlers[0]
    assert isinstance(handler, RotatingFileHandler)
    handler.close()
    handler.stream = _Broken()  # type: ignore[assignment]
    for number in range(3):
        logger.info("line %d", number)
    listener.stop()

    assert capsys.readouterr().err.count("cannot be written") == 1


@pytest.mark.parametrize("service", [database.SERVICE, intake.SERVICE, broker.SERVICE])
def test_each_service_writes_its_log_file_in_its_folder(
    service: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Stub:
        def __init__(self, **kwargs: object) -> None:
            pass

        def request_stop(self, signum: int = 0, frame: object = None) -> None:
            pass

        def run(self, *args: object) -> int:
            logging.getLogger("vhd_data.test").info("running")
            return 0

    monkeypatch.setattr(entry, "LOGS", tmp_path)
    monkeypatch.setattr(entry, "Reader", lambda *args: object())
    monkeypatch.setattr(database, "Database", Stub)
    monkeypatch.setattr(database, "Paths", object)
    monkeypatch.setattr(intake, "Intake", Stub)
    monkeypatch.setattr(broker, "Broker", Stub)
    monkeypatch.setattr(intake, "server", lambda *args: object())
    monkeypatch.setattr(signal, "signal", lambda signum, handler: None)
    started: list[QueueListener] = []
    start = filelog.start

    def spy(handler: logging.Handler, logger: logging.Logger) -> QueueListener:
        started.append(start(handler, logger))
        return started[-1]

    monkeypatch.setattr(filelog, "start", spy)
    root = logging.getLogger()
    monkeypatch.setattr(root, "level", logging.INFO)
    before = list(root.handlers)
    try:
        assert entry.main([service]) == 0
        assert eventually(lambda: f"vhd-{service} INFO running" in (tmp_path / "child.log").read_text())
    finally:
        for listener in started:
            listener.stop()
            for handler in listener.handlers:
                handler.close()
        for handler in root.handlers[len(before) :]:
            root.removeHandler(handler)
            handler.close()
