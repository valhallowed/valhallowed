"""The generations volume: what each child was handed, and the install's state beside it.

    <root>/state.json                           the newest generation, what each child holds, what vhd apply applied
    <root>/<child id>/<port>/secrets.json       what that world's runtime reads (B1), secrets first
    <root>/<child id>/<port>/generation.json
    <root>/<service>/secrets.json               what that data-layer service reads (B1), secrets first
    <root>/<service>/generation.json
    <root>/.lock                                held by whichever writes: the control plane or vhd apply
    <root>/.apply.lock                          held by vhd apply for its whole run

A world's container mounts only the directory for its own port, and a service's only its own,
so the root, state.json included, is the control plane's and vhd's alone, and a world whose port changes reads its new
documents only in the container vhd apply creates for that port.
"""

import fcntl
import json
import os
import shutil
import time
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from vhd_control.manifest import Limits
from vhd_control.reconcile import Child, Generation, Restore, Service

STATE_FILE = "state.json"
GENERATION_FILE = "generation.json"
SECRETS_FILE = "secrets.json"


@dataclass(frozen=True)
class Handed[T: (Child, Service)]:
    """The documents a child holds, and the generation they were published under."""

    number: int
    child: T


@dataclass
class State:
    generation: Generation | None = None
    handed: dict[str, Handed[Child]] = field(default_factory=dict)
    # What each data-layer service holds, by its name.
    services: dict[str, Handed[Service]] = field(default_factory=dict)
    # The port each world's container was created with, by child id. None until vhd apply has run.
    applied: dict[str, int] | None = None
    # The last time vhd apply restarted worlds that may have had players online, as the server
    # manager confirmed: the generation, and each such world's player count, or None if unknown.
    override: dict[str, object] | None = None
    # The services vhd apply has created containers for, each with the host port it published, if
    # any. None until vhd apply has run with them.
    services_applied: dict[str, int | None] | None = None
    # The child ids whose data volumes each service's container mounts, by service name, as vhd
    # apply created it. Missing for a service until vhd apply has run since the web map mounts them.
    mounts_applied: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # The host folder of the worlds' backups, as the manifest named it when vhd apply created their
    # containers. None until vhd apply has run since backups.
    backups_applied: str | None = None
    # Each world's resource limits as vhd apply created its container with them, by child id. None
    # until vhd apply has run since limits.
    limits_applied: dict[str, Limits] | None = None
    # The restore the server manager asked for in each world, by child id, until its runtime reports
    # how it ended. Empty in a state.json from a release before restores.
    restores: dict[str, Restore] = field(default_factory=dict)


class Busy(Exception):
    """The volume's lock stayed held, by vhd apply or the control plane's own pass, for as long as
    the caller could wait."""


class Store:
    """owner: whom every file and directory is given to, when the writer is someone else. vhd
    apply runs as root; the control plane, which runs as that owner, then writes them too."""

    def __init__(self, root: Path, owner: tuple[int, int] | None = None) -> None:
        self.root = root
        self.owner = owner

    @contextmanager
    def locked(self, wait_s: float | None = None) -> Iterator[None]:
        """Hold the volume's lock, so the control plane and vhd apply never write at once. Given
        wait_s, raise Busy rather than wait longer: an operator action answers within its request's
        time, so it never goes ahead after its caller has given up."""
        with (self.root / ".lock").open("a") as lock:
            if self.owner is not None:
                os.fchown(lock.fileno(), *self.owner)
            _flock(lock.fileno(), wait_s)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def load(self) -> State:
        path = self.root / STATE_FILE
        if not path.exists():
            return State()
        document = json.loads(path.read_text())
        generation = document.get("generation")
        return State(
            generation=None if generation is None else _generation(generation),
            handed={cid: Handed(h["number"], _child(h["child"])) for cid, h in document["handed"].items()},
            services={
                name: Handed(h["number"], _service(h["service"])) for name, h in document.get("services", {}).items()
            },
            applied=document.get("applied"),
            override=document.get("override"),
            services_applied=_services_applied(document.get("services_applied")),
            mounts_applied={name: tuple(ids) for name, ids in document.get("mounts_applied", {}).items()},
            backups_applied=document.get("backups_applied"),
            limits_applied=_limits_applied(document.get("limits_applied")),
            restores={cid: Restore(r["id"], r["backup"]) for cid, r in document.get("restores", {}).items()},
        )

    def save(self, state: State) -> None:
        document = {
            "generation": None if state.generation is None else _generation_document(state.generation),
            "handed": {cid: {"number": h.number, "child": _child_document(h.child)} for cid, h in state.handed.items()},
            "services": {
                name: {"number": h.number, "service": _service_document(h.child)} for name, h in state.services.items()
            },
            "applied": state.applied,
            "override": state.override,
            "services_applied": state.services_applied,
            "mounts_applied": state.mounts_applied,
            "backups_applied": state.backups_applied,
            "limits_applied": None if state.limits_applied is None else _limits_document(state.limits_applied),
            "restores": {cid: {"id": r.id, "backup": r.backup} for cid, r in state.restores.items()},
        }
        # It holds every world's secrets, so only its owner reads it.
        self._write(self.root / STATE_FILE, document, 0o600)

    def hand(self, state: State, child_id: str, child: Child, number: int, disconnect_players: bool = False) -> None:
        """Publish a child's documents under number, and note in state that the child holds them."""
        self.publish(child_id, child, number, disconnect_players)
        state.handed[child_id] = Handed(number, child)

    def publish(self, child_id: str, child: Child, number: int, disconnect_players: bool = False) -> None:
        """Write a child's documents under number into the directory for its port: secrets first,
        the generation second (B1). vhd apply notes a world moving to a new port as holding them
        only once Compose has moved it."""
        directory = self.directory(child_id, child.port)
        self._prepare(directory.parent)
        self._prepare(directory)
        generation, secrets = child.numbered(number, disconnect_players)
        self._write(directory / SECRETS_FILE, secrets, 0o644)
        self._write(directory / GENERATION_FILE, generation, 0o644)

    def serve(self, state: State, service: Service, number: int) -> None:
        """Publish a service's documents under number, secrets first, and note in state that the
        service holds them."""
        directory = self.root / service.name
        self._prepare(directory)
        generation, secrets = service.numbered(number)
        self._write(directory / SECRETS_FILE, secrets, 0o644)
        self._write(directory / GENERATION_FILE, generation, 0o644)
        state.services[service.name] = Handed(number, service)

    def serves(self, name: str) -> bool:
        """Whether the service's directory has both of its files."""
        return _has_documents(self.root / name)

    def holds(self, child_id: str, port: int) -> bool:
        """Whether the directory for port has both of the child's files."""
        return _has_documents(self.directory(child_id, port))

    def _prepare(self, directory: Path) -> None:
        """Make a directory of documents, readable by its child and owned as the store is."""
        directory.mkdir(exist_ok=True)
        directory.chmod(0o755)
        if self.owner is not None:
            os.chown(directory, *self.owner)

    def directory(self, child_id: str, port: int) -> Path:
        """Where a child's documents live while its container runs on port: its subpath."""
        return self.root / child_id / str(port)

    def prune(self, ports: Mapping[str, int], removed: Collection[str]) -> None:
        """Remove what no container mounts any more: a removed child's directory, and a world's
        old ports once Compose has moved it. A directory the store never handed is left alone."""
        for child_id in removed:
            shutil.rmtree(self.root / child_id, ignore_errors=True)
        for child_id, port in ports.items():
            directory = self.root / child_id
            if not directory.is_dir():
                continue
            for stale in directory.iterdir():
                if stale.name == str(port):
                    continue
                if stale.is_dir():
                    shutil.rmtree(stale)
                else:
                    stale.unlink()

    def _write(self, path: Path, document: object, mode: int) -> None:
        """Write whole and flushed to disk, then move into place, so a reader never sees half a
        file and a crash never leaves an empty one. The file has its mode and owner from the
        start: state.json holds every secret, so no moment may find it readable to others."""
        temporary = path.with_name(f".{path.name}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(descriptor, "w") as file:
            os.fchmod(file.fileno(), mode)
            if self.owner is not None:
                os.fchown(file.fileno(), *self.owner)
            file.write(json.dumps(document, sort_keys=True))
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def _flock(descriptor: int, wait_s: float | None) -> None:
    if wait_s is None:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        return
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise Busy from None
            time.sleep(0.05)


def _child_document(child: Child) -> dict[str, object]:
    return {"world": child.world, "port": child.port, "generation": child.generation, "secrets": child.secrets}


def _child(document: Mapping[str, Any]) -> Child:
    return Child(
        world=cast(str, document["world"]),
        port=cast(int, document["port"]),
        generation=cast(dict[str, object], document["generation"]),
        secrets=cast(dict[str, object], document["secrets"]),
    )


def _service_document(service: Service) -> dict[str, object]:
    return {
        "name": service.name,
        "generation": service.generation,
        "secrets": service.secrets,
        "port": service.port,
        "mounts": list(service.mounts),
    }


def _service(document: Mapping[str, Any]) -> Service:
    return Service(
        name=cast(str, document["name"]),
        generation=cast(dict[str, object], document["generation"]),
        secrets=cast(dict[str, object], document["secrets"]),
        port=cast(int | None, document.get("port")),
        mounts=tuple(cast(list[str], document.get("mounts", []))),
    )


def _limits_document(limits: Mapping[str, Limits]) -> dict[str, dict[str, int]]:
    return {cid: {"memory_b": own.memory_b, "cpus": own.cpus} for cid, own in limits.items()}


def _limits(document: Mapping[str, Any]) -> dict[str, Limits]:
    return {cid: Limits(memory_b=cast(int, d["memory_b"]), cpus=cast(int, d["cpus"])) for cid, d in document.items()}


def _limits_applied(document: Mapping[str, Any] | None) -> dict[str, Limits] | None:
    return None if document is None else _limits(document)


def _services_applied(document: object) -> dict[str, int | None] | None:
    """A state.json from a release before the web map lists the services without ports; none of
    them published one."""
    if isinstance(document, list):
        return {name: None for name in cast(list[str], document)}
    return cast(dict[str, int | None] | None, document)


def _generation_document(generation: Generation) -> dict[str, object]:
    return {
        "number": generation.number,
        "children": {c: _child_document(d) for c, d in generation.children.items()},
        "services": {s: _service_document(d) for s, d in generation.services.items()},
        "backups": generation.backups,
        "limits": _limits_document(generation.limits),
    }


def _generation(document: Mapping[str, Any]) -> Generation:
    """A state.json from a release before the data layer has no services, and one from before
    backups no backups folder; the next pass reconciles them, the services with new passwords."""
    return Generation(
        number=cast(int, document["number"]),
        children={c: _child(d) for c, d in cast(dict[str, Any], document["children"]).items()},
        services={s: _service(d) for s, d in cast(dict[str, Any], document.get("services", {})).items()},
        backups=cast(str, document.get("backups", "")),
        limits=_limits(document.get("limits", {})),
    )


def _has_documents(directory: Path) -> bool:
    return (directory / SECRETS_FILE).exists() and (directory / GENERATION_FILE).exists()
