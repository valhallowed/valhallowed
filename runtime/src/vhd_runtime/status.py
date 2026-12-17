"""World truth as the plugin reports it, and the runtime's status sent up to the control plane (B1)."""

import http.client
import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NotRequired, TypedDict
from urllib.request import Request, urlopen

REPORT_TIMEOUT_S = 5

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorldStatus:
    objects: int
    players: int
    # Which write of the file this is. The plugin replaces the file on every write, so each
    # write has its own inode, and its own mtime even where inodes are reused.
    stamp: tuple[int, int]


class Backups(TypedDict):
    """A world's backups in its status: their names, newest first, and why the runtime could not
    take or keep one."""

    names: list[str]
    failure: NotRequired[str]


class Disk(TypedDict, total=False):
    """The free bytes of the disks the runtime writes to: the one holding its data volume, and the
    one holding its backups folder, each beside the free bytes the runtime keeps there. A disk it
    could not measure has neither key."""

    data_free_b: int
    data_reserve_b: int
    backups_free_b: int
    backups_reserve_b: int


# How a restore stands, as the status contract names it.
RestoreOutcome = Literal["restoring", "done", "failed", "rolled-back"]


class Restore(TypedDict):
    """The newest restore the runtime acted on: its id, its outcome, and why."""

    id: str
    outcome: RestoreOutcome
    reason: NotRequired[str]


class Update(TypedDict, total=False):
    """What the runtime's checks of Steam's public game build found: a build other than the installed
    one, which the world installs at its next start, and why the newest check failed."""

    build: str
    failure: str


class RuntimeStatus(TypedDict):
    """One status report, as contracts/game-runtime.status.schema.json defines it."""

    contract: int
    generation: int
    world: str
    state: str
    reason: NotRequired[str]
    game_build: NotRequired[str]
    update: NotRequired[Update]
    objects: NotRequired[int]
    players: NotRequired[int]
    backups: NotRequired[Backups]
    disk: NotRequired[Disk]
    restore: NotRequired[Restore]


Post = Callable[[str, bytes, float], None]


def read_world(path: Path, world: str) -> WorldStatus | None:
    """The plugin's last report on the loaded world, or None if it has written none for this world."""
    try:
        with path.open() as file:
            info = os.fstat(file.fileno())
            data = json.loads(file.read())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("world") != world:
        return None
    objects, players = data.get("objects"), data.get("players")
    # type(), not isinstance(): a JSON true is a Python int, and not an integer in the contract.
    if type(objects) is not int or type(players) is not int or objects < 0 or players < 0:
        return None
    return WorldStatus(objects=objects, players=players, stamp=(info.st_ino, info.st_mtime_ns))


def post(url: str, body: bytes, timeout: float) -> None:
    request = Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")  # noqa: S310
    with urlopen(request, timeout=timeout):  # noqa: S310 - the generation's own control-plane URL
        pass


class Reporter:
    """Sends status to the control plane. Observations fail soft: a failed report
    is logged once and never stops the world."""

    def __init__(self, url: str | None, post: Post = post) -> None:
        self._url = url
        self._post = post
        self._failing = False
        self._logged: RuntimeStatus | None = None

    def send(self, status: RuntimeStatus) -> None:
        # Logged when it changes: a world sends the same report every few seconds for weeks.
        if status != self._logged:
            _log.info("status %s", json.dumps(status, sort_keys=True))
            self._logged = status
        if self._url is None:
            return
        try:
            # UTF-8, not escapes: a reason's character takes at most 4 bytes, not 12, which keeps the
            # largest report within the status listener's bound.
            self._post(self._url, json.dumps(status, ensure_ascii=False).encode(), REPORT_TIMEOUT_S)
        except (OSError, http.client.HTTPException) as error:
            if not self._failing:
                _log.warning("cannot report status to %s: %s", self._url, error)
            self._failing = True
            return
        if self._failing:
            _log.info("status reports reach %s again", self._url)
        self._failing = False
