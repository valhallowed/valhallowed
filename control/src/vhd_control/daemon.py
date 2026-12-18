"""The running control plane: reload the settings, reconcile, and hand each child what it may have.

What a runtime may have depends on what the change costs it (Change cost):
- documents equal but for their number, backups and updates: always, since the runtime adopts
  them in place;
- a restore, at once, even while another change to its world waits: the runtime keeps the backup it
  names from pruning, and itself makes it wait for an empty world, unless vhd apply
  --disconnect-players confirms it;
- anything else restarts its game, so it waits while players may be online (an empty world);
- a new world, a new port, a new backups folder or new resource limits changes its container, so it
  waits for vhd apply.
A data-layer service takes every generation at once: it faces no players, and adopts its
documents in place. Only a service whose container vhd apply has not created as the generation
needs it waits for it: one with no container yet, one published on another host port (the web
map), or one mounting other worlds' volumes than the generation's (the web map, when a world is
added or removed).
vhd apply hands every child its documents itself, once the server manager has confirmed
any restart, so it is also how a waiting change is applied now.
A restore the server manager asks for (POST /restore) stays in the state until the world's runtime
reports how it ended; dropping it then restarts nothing. It rides the world's generation, but a change
to that world that waits for an empty world or for vhd apply does not hold it back: the world is
handed at once an early document (Child.early), the last it was handed with the newest backups,
updates and restore, under the generation's number, and the generation takes the next number with
every document the same, which the other children adopt in place. The world's full documents follow
under it once they may be handed, so the restore keeps its backup from pruning however long the
change waits.
"""

import logging
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vhd_control import hostcheck, layout, logs, manifest
from vhd_control.manifest import InvalidSettings, Settings
from vhd_control.reconcile import Child, Generation, Restore, reconcile
from vhd_control.schemas import Schemas
from vhd_control.status import ServiceView, StatusBook, WorldView
from vhd_control.store import Busy, State, Store

POLL_S = 2.0
WAITS_FOR_APPLY = "vhd apply"
WAITS_FOR_EMPTY = "an empty world"
# How long an operator action waits for the volume's lock, which vhd apply holds for as long as
# Compose takes to stop worlds, minutes at worst: well within the control API's request time, so a
# request is refused before its caller gives up rather than kept waiting.
ACTION_LOCK_WAIT_S = 2.0


class ActionRefused(Exception):
    """An operator action the control plane will not take: an HTTP status and why. Nothing changed."""

    def __init__(self, status: int, why: str) -> None:
        super().__init__(why)
        self.status = status


_log = logging.getLogger(__name__)


@dataclass
class Daemon:
    install: Path
    store: Store
    schemas: Schemas
    book: StatusBook
    # What the host has, read each time status is asked.
    host: Callable[[], hostcheck.Reading] = hostcheck.read
    # Every child's log folder, read-only, and the control plane's own log (docs/architecture.md, Logs).
    logs_root: Path = layout.INSTALL_LOGS
    control_log: Path = layout.CONTROL_LOG_FILE
    _settings: Settings | None = field(default=None, init=False)
    _stamp: tuple[int | None, ...] | None = field(default=None, init=False)
    # Why the newest files were refused, and why the settings they hold were.
    _unreadable: str | None = field(default=None, init=False)
    _refused: str | None = field(default=None, init=False)
    _pending: dict[str, tuple[int, str]] = field(default_factory=dict, init=False)
    # The generation each service waits for vhd apply with, by service name.
    _pending_services: dict[str, int] = field(default_factory=dict, init=False)
    _worlds: frozenset[str] = field(default=frozenset(), init=False)
    _failing: str | None = field(default=None, init=False)

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.step()
            # A failed pass, such as a full disk, must not end the control plane: its listeners
            # keep answering, and the next pass tries again.
            except Exception as error:
                if str(error) != self._failing:
                    _log.exception("a reconcile pass failed; retrying every %s s", POLL_S)
                self._failing = str(error)
            else:
                self._failing = None
            stop.wait(POLL_S)

    def request_restore(self, world: str, backup: str) -> Restore:
        """An operator action, validated here (G6): restore one of the world's backups, one its
        runtime has reported, kept in the state for the next pass to hand in the world's generation.
        The same request again, while that restore is under way, gets the same id; one for another
        backup replaces it. Raises ActionRefused, having changed nothing."""
        try:
            with self.store.locked(ACTION_LOCK_WAIT_S):
                state = self.store.load()
                if state.generation is None:
                    raise ActionRefused(503, "the install has no generation yet; run vhd apply")
                cid = next((c for c, child in state.generation.children.items() if child.world == world), None)
                if cid is None:
                    raise ActionRefused(404, f"the install runs no world {world}")
                reported = self.book.view(world).report
                report = reported or {}
                names = report.get("backups", {}).get("names")
                if names is None:
                    raise ActionRefused(409, _unreported(world, reported is None, cid in (state.applied or {})))
                if backup not in names:
                    why = f"{world}'s runtime has not reported backup {backup}; vhd backups {world} lists its backups"
                    raise ActionRefused(409, why)
                kept = state.restores.get(cid)
                if kept is not None and kept.backup == backup and not _finished(kept, report):
                    return kept
                restore = Restore(secrets.token_hex(16), backup)
                state.restores[cid] = restore
                self.store.save(state)
        except Busy:
            raise ActionRefused(503, "the install's state is busy, as while vhd apply runs; try again") from None
        _log.info("restore %s of %s's backup %s asked for", restore.id, world, backup)
        return restore

    def logs(self, request: dict[str, Any]) -> list[str]:
        """An operator action, validated here (G6) against the install: the newest lines of the log
        a request meeting contracts/control.logs.schema.json names. It takes no lock, as status
        does. Raises ActionRefused for a world or a service the install does not run."""
        count: int = request["lines"]
        if request.get("control_plane"):
            return logs.newest(self.control_log, count)
        state = self.store.load()
        if state.generation is None:
            raise ActionRefused(503, "the install has no generation yet; run vhd apply")
        if "service" in request:
            name: str = request["service"]
            if name not in state.generation.services:
                raise ActionRefused(404, f"the install runs no service {name}")
            return logs.newest(self.logs_root / name / logs.LOG_FILE, count)
        world: str = request["world"]
        # A world the manifest dropped keeps its log until vhd apply removes its container.
        running = {handed.child.world: cid for cid, handed in state.handed.items()}
        running.update({child.world: cid for cid, child in state.generation.children.items()})
        if world not in running:
            raise ActionRefused(404, f"the install runs no world {world}")
        return logs.newest(self.logs_root / running[world] / logs.LOG_FILE, count)

    def worlds(self) -> frozenset[str]:
        """The worlds that may report status: the newest generation's, and any the manifest
        dropped whose containers vhd apply has not removed yet."""
        return self._worlds

    def step(self) -> None:
        """One pass: reload changed settings, reconcile, and hand on what may go now."""
        self._reload()
        with self.store.locked():
            state = self.store.load()
            # From what runs, not from the settings: a manifest refused since keeps every running
            # world reporting.
            self._worlds = _worlds(state)
            if self._settings is None:
                return
            changed = self._drop_finished(state)
            try:
                generation = reconcile(self._settings, state.generation, restores=state.restores)
            except InvalidSettings as error:
                self._refused = self._log_refusal(str(error), self._refused)
                return
            self._refused = None
            # A world the manifest no longer has keeps no restore.
            for cid in [cid for cid in state.restores if cid not in generation.children]:
                del state.restores[cid]
                changed = True
            changed = changed or generation is not state.generation
            waiting = {cid: self._waits_for(state, cid, c, generation) for cid, c in generation.children.items()}
            generation, early = self._hand_early(state, generation, waiting)
            changed = changed or early
            pending: dict[str, tuple[int, str]] = {}
            for cid, child in generation.children.items():
                waits = waiting[cid]
                if waits is not None:
                    pending[cid] = (generation.number, waits)
                elif state.handed[cid].number != generation.number:
                    self.store.hand(state, cid, child, generation.number)
                    changed = True
            pending_services, served = self._serve(state, generation)
            changed = changed or served
            state.generation = generation
            if changed:
                self.store.save(state)
            self._worlds = _worlds(state)
        for cid, (number, waits) in pending.items():
            if self._pending.get(cid) != (number, waits):
                _log.info("generation %d for %s waits for %s", number, generation.children[cid].world, waits)
        for name, number in pending_services.items():
            if self._pending_services.get(name) != number:
                _log.info("generation %d for the %s service waits for %s", number, name, WAITS_FOR_APPLY)
        self._pending = pending
        self._pending_services = pending_services

    def _hand_early(
        self, state: State, generation: Generation, waiting: dict[str, str | None]
    ) -> tuple[Generation, bool]:
        """A change that waits must not hold a restore back: hand each world whose change waits an
        early document, once it differs from what the world holds, under the generation's number.
        The runtime adopts it in place, or gates its restore itself. A world whose full documents
        then differ from what it holds needs the next number, so the generation takes it, as it
        is, and the others adopt it in place. Returns the generation, and whether any was handed."""
        handed_any = renumber = False
        for cid, waits in waiting.items():
            held = state.handed.get(cid)
            if waits is None or held is None or held.number >= generation.number:
                continue
            early = held.child.early(generation.children[cid])
            if early == held.child:
                continue
            self.store.hand(state, cid, early, generation.number)
            handed_any = True
            renumber = renumber or early != generation.children[cid]
        return (generation.renumbered() if renumber else generation), handed_any

    def _serve(self, state: State, generation: Generation) -> tuple[dict[str, int], bool]:
        """Hand each service the generation, unless vhd apply has not created its container yet, or
        created it on another host port or without the worlds' volumes it mounts now. Returns the
        generation each such service waits for, and whether any was handed one."""
        pending: dict[str, int] = {}
        served = False
        applied = state.services_applied or {}
        for name, service in generation.services.items():
            mounted = state.mounts_applied.get(name, ())
            if name not in applied or applied[name] != service.port or mounted != service.mounts:
                pending[name] = generation.number
            elif name not in state.services or state.services[name].number != generation.number:
                self.store.serve(state, service, generation.number)
                served = True
        return pending, served

    def status(self) -> dict[str, Any] | None:
        """What GET /status returns (contracts/control.status.schema.json), or None before the
        first generation. It takes no lock, so vhd apply can ask while it holds the volume's."""
        state = self.store.load()
        if state.generation is None:
            return None
        worlds: dict[str, object] = {
            child.world: self._world_entry(state, cid, child) for cid, child in state.generation.children.items()
        }
        for cid, handed in state.handed.items():
            if cid in state.generation.children:
                continue
            removed = self._entry(self.book.view(handed.child.world))
            removed.update(
                published=handed.number,
                removed=True,
                pending={"generation": state.generation.number, "waits_for": WAITS_FOR_APPLY},
            )
            worlds[handed.child.world] = removed
        services: dict[str, object] = {}
        for name in state.generation.services:
            entry = self._entry(self.book.service(name))
            served = state.services.get(name)
            if served is not None:
                entry["published"] = served.number
            if name in self._pending_services:
                entry["pending"] = {"generation": self._pending_services[name], "waits_for": WAITS_FOR_APPLY}
            services[name] = entry
        document: dict[str, Any] = {
            "contract": 2,
            "generation": state.generation.number,
            "worlds": worlds,
            "services": services,
        }
        found = hostcheck.shortfalls(state.generation.limits.values(), self.host())
        # A world with no current report, as a stopped one, has no reading, and so no warning.
        views = {child.world: self.book.view(child.world) for child in state.generation.children.values()}
        found += hostcheck.disk_shortfalls(
            {world: view.report for world, view in views.items() if view.state != "unknown"}
        )
        if found:
            document["shortfalls"] = found
        if self.refused is not None:
            document["refused"] = self.refused
        if state.override is not None:
            document["override"] = state.override
        return document

    def _world_entry(self, state: State, cid: str, child: Child) -> dict[str, Any]:
        entry = self._entry(self.book.view(child.world))
        handed = state.handed.get(cid)
        if handed is not None:
            entry["published"] = handed.number
        pending = self._pending.get(cid)
        if pending is not None:
            entry["pending"] = {"generation": pending[0], "waits_for": pending[1]}
        kept = state.restores.get(cid)
        if kept is not None:
            entry["restore"] = {"id": kept.id, "backup": kept.backup}
            report = entry.get("report", {})
            acted = report.get("restore", {}).get("id")
            # Handed, the restore waits in the runtime, which still runs an older generation.
            if (
                pending is None
                and handed is not None
                and acted != kept.id
                and report.get("generation", 0) < handed.number
            ):
                entry["pending"] = {"generation": handed.number, "waits_for": WAITS_FOR_EMPTY}
        return entry

    @staticmethod
    def _entry(view: WorldView | ServiceView) -> dict[str, Any]:
        """A child's state, with its last report and that report's age when there is one."""
        entry: dict[str, Any] = {"state": view.state}
        if view.report is not None and view.age_s is not None:
            entry["report"] = view.report
            entry["report_age_s"] = round(view.age_s, 1)
        return entry

    @property
    def refused(self) -> str | None:
        """Why the newest manifest or secrets were refused, or None while they run."""
        return self._unreadable or self._refused

    def _drop_finished(self, state: State) -> bool:
        """Drop each restore its runtime reports finished: the generation then no longer carries it,
        which restarts nothing (Child.restarts). Returns whether any went."""
        finished = [
            cid
            for cid, kept in state.restores.items()
            if cid in state.handed and _finished(kept, self.book.view(state.handed[cid].child.world).report or {})
        ]
        for cid in finished:
            _log.info("restore %s finished; the generation drops it", state.restores.pop(cid).id)
        return bool(finished)

    def _waits_for(self, state: State, child_id: str, child: Child, generation: Generation) -> str | None:
        handed = state.handed.get(child_id)
        if (
            state.applied is None
            or state.applied.get(child_id) != child.port
            or state.backups_applied != generation.backups
            or state.limits_applied is None
            or state.limits_applied.get(child_id) != generation.limits[child_id]
            or handed is None
        ):
            return WAITS_FOR_APPLY
        if not handed.child.restarts(child) or self.book.view(child.world).empty:
            return None
        return WAITS_FOR_EMPTY

    def _reload(self) -> None:
        stamp = tuple(_mtime(self.install / name) for name in (manifest.MANIFEST_TOML, manifest.SECRETS_TOML))
        if stamp == self._stamp:
            return
        try:
            self._settings = manifest.load(self.install, self.schemas)
        except InvalidSettings as error:
            self._unreadable = self._log_refusal(str(error), self._unreadable)
            self._stamp = stamp
            return
        # Noted only once the files were read, so a pass that failed otherwise tries again.
        self._stamp = stamp
        self._unreadable = None
        _log.info("settings read from %s", self.install)

    @staticmethod
    def _log_refusal(reason: str, before: str | None) -> str:
        if reason != before:
            _log.error("refused: %s; the last good generation keeps running", reason)
        return reason


def _finished(kept: Restore, report: dict[str, Any]) -> bool:
    """Whether the runtime's report says how this restore ended."""
    acted = report.get("restore", {})
    return bool(acted.get("id") == kept.id and acted.get("outcome") != "restoring")


def _unreported(world: str, silent: bool, created: bool) -> str:
    """Why a restore cannot be checked against a world's backups yet, and what would change that."""
    if not created:
        return f"{world} has no container yet; run vhd apply, then vhd backups {world} once it reports"
    if silent:
        return f"{world}'s runtime has not reported since the control plane started; try again once it does"
    return f"{world}'s runtime has not reported its backups yet, as while it installs; try again once it has"


def _worlds(state: State) -> frozenset[str]:
    """The worlds that may report: the newest generation's, and those still handed documents."""
    named = [] if state.generation is None else [child.world for child in state.generation.children.values()]
    return frozenset(named + [handed.child.world for handed in state.handed.values()])


def _mtime(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return None
