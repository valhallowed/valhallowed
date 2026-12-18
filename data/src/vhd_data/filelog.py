"""A data-layer service's log file, beside its log to Docker (docs/architecture.md, Logs).

The file handler runs on a thread of its own behind a bounded queue, so a disk that hangs can only
cost file lines, never hold up the process that logs. control/, runtime/ and data/ each keep a copy
of this module, since each image ships its own package alone: a fix to one is made to all three."""

import atexit
import logging
import os
import queue
import sys
import threading
import time
from io import TextIOWrapper
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from pathlib import Path

# A log file this big is closed, and a new one starts; one before it is kept.
LOG_FILE_MAX_BYTES = 8 * 1024 * 1024
# The file's name in the service's folder; the one before it is this name and ".1". The control
# plane reads it by this name.
LOG_FILE = "child.log"
# Lines waiting for the file; one more is dropped, and counted.
QUEUE_MAX = 10000
# The file says at most this often, in seconds, that lines were dropped.
DROP_REPORT_S = 60
# How long the process waits at its exit for the file to take what is queued.
FLUSH_WAIT_S = 2
# Readable by any user: the control plane reads the files its children write, and runs as the
# install folder's owner, not as the children's user.
FILE_MODE = 0o644


class OneEvent(logging.Formatter):
    """Writes each record on one line: a traceback's newlines are escaped, so a line is one event."""

    def format(self, record: logging.LogRecord) -> str:
        return super().format(record).replace("\r", "\\r").replace("\n", "\\n")


class _File(RotatingFileHandler):
    """The log file. A write that fails warns once to standard error, then stays silent."""

    failures = 0

    def _open(self) -> TextIOWrapper:
        opened = super()._open()
        try:
            os.chmod(self.baseFilename, FILE_MODE)
        except OSError:
            opened.close()
            raise
        return opened

    def handleError(self, record: logging.LogRecord) -> None:
        self.failures += 1
        if self.failures == 1:
            sys.stderr.write(f"the log file {self.baseFilename} cannot be written; logging to Docker only\n")


class _Queue(QueueHandler):
    """Hands a record to the file's thread without ever waiting: a full queue drops it."""

    def __init__(self, records: "queue.Queue[logging.LogRecord]") -> None:
        super().__init__(records)
        self._lock = threading.Lock()
        self._dropped = 0
        self._warned = False

    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            with self._lock:
                self._dropped += 1
                first = self._dropped == 1 and not self._warned
                self._warned = True
            if first:
                sys.stderr.write("the log file is behind; dropping its lines, and logging to Docker\n")

    def take_dropped(self) -> int:
        with self._lock:
            dropped, self._dropped = self._dropped, 0
        return dropped


class _Listener(QueueListener):
    """Writes the queue's records to the file, and says in it, at most once a minute, how many were dropped."""

    def __init__(self, records: "queue.Queue[logging.LogRecord]", sender: _Queue, *handlers: logging.Handler) -> None:
        super().__init__(records, *handlers)
        self._sender = sender
        self._reported = time.monotonic()

    def handle(self, record: logging.LogRecord) -> None:
        super().handle(record)
        if time.monotonic() - self._reported < DROP_REPORT_S:
            return
        dropped = self._sender.take_dropped()
        if dropped:
            self._reported = time.monotonic()
            note = logging.LogRecord("vhd", logging.WARNING, "", 0, "%d log lines dropped", (dropped,), None)
            super().handle(note)


def start(handler: logging.Handler, logger: logging.Logger, capacity: int = QUEUE_MAX) -> QueueListener:
    """Send what logger logs to handler on a thread of its own, behind a queue of capacity records. At
    exit, the process waits a moment for the queue to empty."""
    records: queue.Queue[logging.LogRecord] = queue.Queue(capacity)
    sender = _Queue(records)
    listener = _Listener(records, sender, handler)
    listener.start()
    logger.addHandler(sender)

    def flush() -> None:
        stopper = threading.Thread(target=_stop, args=(listener,), daemon=True)
        stopper.start()
        stopper.join(FLUSH_WAIT_S)

    atexit.register(flush)
    return listener


def _stop(listener: QueueListener) -> None:
    try:
        listener.stop()
    except queue.Full:
        pass


def attach(path: Path, logger: logging.Logger, log_format: str) -> QueueListener | None:
    """Add a rotating file handler for path to logger, writing each record in log_format after its
    time. A file that cannot be opened is a warning to the logger's other handlers and nothing
    more: the process goes on, logging to Docker alone. Returns the listener that writes the file,
    or None when it cannot be."""
    try:
        handler = _File(path, maxBytes=LOG_FILE_MAX_BYTES, backupCount=1, encoding="utf-8", delay=False)
    except OSError as error:
        logger.warning("the log file %s cannot be written (%s); logging to Docker only", path, error.strerror)
        return None
    handler.setFormatter(OneEvent("%(asctime)s " + log_format))
    return start(handler, logger)
