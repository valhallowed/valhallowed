import io
import logging
import signal
import stat
from collections.abc import Iterator
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from vhd_runtime import __main__ as entry
from vhd_runtime import filelog
from vhd_runtime.supervisor import Paths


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
    assert filelog.attach(path, logger)

    try:
        raise RuntimeError("first line\nsecond line")
    except RuntimeError:
        logger.exception("a pass failed")
    logger.info("settings read")

    lines = path.read_text().splitlines()
    assert "vhd-runtime ERROR a pass failed\\nTraceback (most recent call last):\\n" in lines[0]
    assert "RuntimeError: first line\\nsecond line" in lines[0]
    assert lines[1].endswith("vhd-runtime INFO settings read")
    assert len(lines) == 2
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_a_log_file_rotates_at_its_bound_and_keeps_one_before_it(
    tmp_path: Path, logger: logging.Logger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(filelog, "LOG_FILE_MAX_BYTES", 1000)
    path = tmp_path / "child.log"
    filelog.attach(path, logger)

    for number in range(100):
        logger.info("event %03d %s", number, "x" * 40)

    assert sorted(p.name for p in tmp_path.iterdir()) == ["child.log", "child.log.1"]
    assert path.stat().st_size <= 1000
    assert (tmp_path / "child.log.1").stat().st_size <= 1000
    assert "event 099" in path.read_text()
    assert stat.S_IMODE((tmp_path / "child.log.1").stat().st_mode) == 0o644


def test_a_file_that_cannot_be_written_leaves_logging_to_docker(tmp_path: Path, logger: logging.Logger) -> None:
    docker = io.StringIO()
    logger.addHandler(logging.StreamHandler(docker))

    assert not filelog.attach(tmp_path / "missing" / "child.log", logger)
    logger.info("still running")

    assert "cannot be written" in docker.getvalue()
    assert "logging to Docker only" in docker.getvalue()
    assert docker.getvalue().endswith("still running\n")
    assert not any(isinstance(h, RotatingFileHandler) for h in logger.handlers)


def test_the_supervisor_writes_its_log_file_in_its_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Stub:
        def __init__(self, paths: Paths, reader: object) -> None:
            pass

        def request_stop(self, signum: int, frame: object) -> None:
            pass

        def run(self) -> int:
            logging.getLogger("vhd_runtime.test").info("running")
            return 0

    monkeypatch.setattr(entry, "Paths", lambda: Paths(logs=tmp_path))
    monkeypatch.setattr(entry, "Reader", lambda generation, contracts: object())
    monkeypatch.setattr(entry, "Supervisor", Stub)
    monkeypatch.setattr(signal, "signal", lambda signum, handler: None)
    root = logging.getLogger()
    monkeypatch.setattr(root, "level", logging.INFO)
    before = list(root.handlers)
    try:
        assert entry.supervise() == 0
        assert "vhd-runtime INFO running" in (tmp_path / "child.log").read_text()
    finally:
        for handler in root.handlers[len(before) :]:
            root.removeHandler(handler)
            handler.close()
