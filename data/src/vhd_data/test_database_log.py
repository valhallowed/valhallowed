import io
import logging
import threading
from pathlib import Path

import pytest

from vhd_data import database, filelog
from vhd_data.database import OUTPUT_LINE_MAX, Database, Paths, forward_output
from vhd_data.documents import Documents, IncompleteDocuments, InvalidDocuments, Reader


class Scripted(Reader):
    """A reader that answers each read with the next outcome in its script."""

    def __init__(self, *script: Documents | Exception | None) -> None:
        self._script = list(script)

    def read(self) -> Documents | None:
        outcome = self._script.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_a_refusal_is_logged_once_until_it_changes_or_a_generation_is_read(caplog: pytest.LogCaptureFixture) -> None:
    documents = Documents(2, {}, {})
    reader = Scripted(
        InvalidDocuments("a"),
        InvalidDocuments("a"),
        IncompleteDocuments("later"),
        InvalidDocuments("a"),
        InvalidDocuments("b"),
        documents,
        InvalidDocuments("b"),
    )
    database = Database(paths=Paths(generation=Path("/none")), reader=reader)
    with caplog.at_level(logging.ERROR):
        results = [database._read() for _ in range(7)]
    assert results == [None, None, None, None, None, documents, None]
    refusals = [record.getMessage() for record in caplog.records if "refused this generation" in record.getMessage()]
    assert refusals == [
        "refused this generation: a",
        "refused this generation: b",
        "refused this generation: b",
    ]


def test_postgresqls_output_reaches_the_log_a_line_at_a_time(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="vhd_data.database")
    forward_output(io.BytesIO(b"LOG:  database system is ready\nWARNING:  odd\x1b[0m\xc2\x9b2J\r\nlast"))

    assert caplog.messages == [
        "postgres: LOG:  database system is ready",
        "postgres: WARNING:  odd?[0m?2J",
        "postgres: last",
    ]


def test_a_postgresql_output_line_is_bounded_and_says_it_was_cut(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="vhd_data.database")
    exact = b"y" * OUTPUT_LINE_MAX
    forward_output(io.BytesIO(b"x" * (OUTPUT_LINE_MAX + 100) + b"\n" + exact + b"\nnext\n"))

    assert caplog.messages == [
        f"postgres: {'x' * OUTPUT_LINE_MAX} [cut]",
        f"postgres: {'y' * OUTPUT_LINE_MAX}",
        "postgres: next",
    ]


def test_a_stalled_log_file_never_holds_up_postgresqls_output_reader() -> None:
    release = threading.Event()

    class Stalled(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            release.wait(10)

    logger = logging.getLogger("vhd_data.database")
    listener = filelog.start(Stalled(), logger, capacity=5)
    try:
        reader = threading.Thread(target=forward_output, args=(io.BytesIO(b"line\n" * 200),), daemon=True)
        reader.start()
        reader.join(5)

        assert not reader.is_alive()
    finally:
        logger.removeHandler(next(h for h in logger.handlers if isinstance(h, filelog._Queue)))
        release.set()
        # The queue may still be full: stop as the process's exit does, which allows for that.
        filelog._stop(listener)


def test_a_reader_that_can_log_no_more_still_reads_postgresqls_output(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("no logging")

    monkeypatch.setattr(database._log, "info", broken)
    monkeypatch.setattr(database._log, "exception", lambda *args, **kwargs: None)
    stream = io.BytesIO(b"line\n" * 100_000)

    forward_output(stream)

    assert stream.read() == b""
