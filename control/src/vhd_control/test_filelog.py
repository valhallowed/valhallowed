import io
import logging
import stat
from collections.abc import Iterator
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from vhd_control import cli, filelog, layout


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
    path = tmp_path / "control-plane.log"
    assert filelog.attach(path, logger)

    try:
        raise RuntimeError("first line\nsecond line")
    except RuntimeError:
        logger.exception("a pass failed")
    logger.info("settings read")

    lines = path.read_text().splitlines()
    assert "vhd ERROR a pass failed\\nTraceback (most recent call last):\\n" in lines[0]
    assert "RuntimeError: first line\\nsecond line" in lines[0]
    assert lines[1].endswith("vhd INFO settings read")
    assert len(lines) == 2
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_a_log_file_rotates_at_its_bound_and_keeps_one_before_it(
    tmp_path: Path, logger: logging.Logger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(filelog, "LOG_FILE_MAX_BYTES", 1000)
    path = tmp_path / "control-plane.log"
    filelog.attach(path, logger)

    for number in range(100):
        logger.info("event %03d %s", number, "x" * 40)

    assert sorted(p.name for p in tmp_path.iterdir()) == ["control-plane.log", "control-plane.log.1"]
    assert path.stat().st_size <= 1000
    assert (tmp_path / "control-plane.log.1").stat().st_size <= 1000
    assert "event 099" in path.read_text()
    assert stat.S_IMODE((tmp_path / "control-plane.log.1").stat().st_mode) == 0o644


def test_a_file_that_cannot_be_written_leaves_logging_to_docker(tmp_path: Path, logger: logging.Logger) -> None:
    docker = io.StringIO()
    logger.addHandler(logging.StreamHandler(docker))

    assert not filelog.attach(tmp_path / "missing" / "control-plane.log", logger)
    logger.info("still running")

    assert "cannot be written" in docker.getvalue()
    assert "logging to Docker only" in docker.getvalue()
    assert docker.getvalue().endswith("still running\n")
    assert not any(isinstance(h, RotatingFileHandler) for h in logger.handlers)


def test_the_daemon_writes_its_log_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "control-plane.log"
    monkeypatch.setattr(layout, "CONTROL_LOG_FILE", log)
    monkeypatch.setattr(cli, "daemon", lambda schemas: logging.getLogger("vhd_control.test").info("running"))
    root = logging.getLogger()
    monkeypatch.setattr(root, "level", logging.INFO)
    before = list(root.handlers)
    try:
        assert cli.main(["daemon"], io.StringIO()) == 0
        assert "running" in log.read_text()
    finally:
        for handler in root.handlers[len(before) :]:
            root.removeHandler(handler)
            handler.close()
