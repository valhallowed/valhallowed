"""Reading a log's newest lines, for the control API's GET /logs (docs/architecture.md, Logs).

A log is its current file and the one before it, the file's name and ".1", each bounded by the
writer at 8 MiB. Lines are read back from each file's end, so a request reads no more of a file than
its lines need, and never more than SCAN_MAX_BYTES of it. A line written as the log rotates, while it
is read, may be missed or read twice."""

import re
from pathlib import Path

# A child's log file in its folder; the one before it is this name and ".1". The children write it
# by this name: runtime/src/vhd_runtime/filelog.py, LOG_FILE, and the data layer's alike.
LOG_FILE = "child.log"
# A line longer than this many characters is cut, and says so (contracts/control.logs-reply.schema.json).
LINE_MAX = 8192
CUT = " [cut]"
# A reply's lines, at most this many bytes in UTF-8: past it, the oldest are left out
# (contracts/control.logs.schema.json), so a reply is written well within a request's time.
REPLY_MAX_BYTES = 4 * 1024 * 1024
# How much of a file is read back, at most: a little more than the writers' bound, so a file that
# keeps to it is read whole when its lines are asked for.
SCAN_MAX_BYTES = 9 * 1024 * 1024
BLOCK = 64 * 1024
# Control characters but the tab, C1's among them: a terminal prints the lines as they are.
UNPRINTABLE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f]")


def newest(path: Path, count: int) -> list[str]:
    """The newest count lines of the log whose current file is path, oldest first, as many as fit in
    REPLY_MAX_BYTES: none when it has not been written yet. The newest line may be one still being
    written, and come cut short."""
    lines = _tail(path, count)
    if len(lines) < count:
        lines = _tail(path.with_name(path.name + ".1"), count - len(lines)) + lines
    kept: list[str] = []
    size = 0
    for line in map(_printable, reversed(lines)):
        size += len(line.encode())
        if size > REPLY_MAX_BYTES:
            break
        kept.append(line)
    return kept[::-1]


def _tail(path: Path, count: int) -> list[bytes]:
    """The newest count lines of one file, oldest first. A first line read only in part, because
    the scan stopped before its start, is left out."""
    try:
        file = path.open("rb")
    except FileNotFoundError:
        return []
    with file:
        end = file.seek(0, 2)
        floor = max(0, end - SCAN_MAX_BYTES)
        position, newlines = end, 0
        blocks: list[bytes] = []
        # One newline more than the lines asked for: the first line read may have begun earlier.
        while position > floor and newlines <= count:
            step = min(BLOCK, position - floor)
            position -= step
            file.seek(position)
            block = file.read(step)
            blocks.append(block)
            newlines += block.count(b"\n")
    read = b"".join(reversed(blocks))
    lines = read.split(b"\n")
    if lines[-1] == b"":
        lines.pop()
    if position > 0 and lines:
        lines.pop(0)
    return lines[-count:] if count > 0 else []


def _printable(raw: bytes) -> str:
    line = UNPRINTABLE.sub("?", raw.rstrip(b"\r").decode("utf-8", "replace"))
    return line[:LINE_MAX] + CUT if len(line) > LINE_MAX else line
