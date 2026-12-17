"""The control plane's log file, beside its log to Docker (docs/architecture.md, Logs)."""

import logging
import os
from io import TextIOWrapper
from logging.handlers import RotatingFileHandler
from pathlib import Path

# A log file this big is closed, and a new one starts; one before it is kept.
LOG_FILE_MAX_BYTES = 8 * 1024 * 1024
LOG_FORMAT = "vhd %(levelname)s %(message)s"
# Readable by any user: the control plane reads the files its children write, and runs as the
# install folder's owner, not as the children's user.
FILE_MODE = 0o644


class OneEvent(logging.Formatter):
    """Writes each record on one line: a traceback's newlines are escaped, so a line is one event."""

    def format(self, record: logging.LogRecord) -> str:
        return super().format(record).replace("\r", "\\r").replace("\n", "\\n")


class _Handler(RotatingFileHandler):
    def _open(self) -> TextIOWrapper:
        opened = super()._open()
        os.chmod(self.baseFilename, FILE_MODE)
        return opened


def attach(path: Path, logger: logging.Logger) -> bool:
    """Add a rotating file handler for path to logger. A file that cannot be opened is a warning to
    the logger's other handlers and nothing more: the process goes on, logging to Docker alone.
    Returns whether the file is being written."""
    try:
        handler = _Handler(path, maxBytes=LOG_FILE_MAX_BYTES, backupCount=1, encoding="utf-8", delay=False)
    except OSError as error:
        logger.warning("the log file %s cannot be written (%s); logging to Docker only", path, error.strerror)
        return False
    handler.setFormatter(OneEvent("%(asctime)s " + LOG_FORMAT))
    logger.addHandler(handler)
    return True
