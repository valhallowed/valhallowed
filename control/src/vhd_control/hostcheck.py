"""The host check: what the manifest asks of the host, against what the host has (docs/architecture.md).

The control plane holds no Docker socket (G13), so it reads the host from its own container: its
Compose service sets no memory limit, CPU limit or CPU set, so /proc/meminfo's MemTotal and the CPUs
its process may run on are the host's. A value it cannot read is not checked.
"""

import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from vhd_control import layout
from vhd_control.manifest import Limits

MEMINFO = Path("/proc/meminfo")
# What each disk the install writes to must keep free: what a world's runtime leaves free when it
# takes a backup, runtime/src/vhd_runtime/backups.py's RESERVE, which a test holds equal.
MIN_FREE_B = 1 << 30


@dataclass(frozen=True)
class Disk:
    free_b: int
    # What the install keeps on it: "worlds" and "backups", in that order.
    holds: tuple[str, ...]


@dataclass(frozen=True)
class Reading:
    """What the host has. None where it could not be read."""

    memory_b: int | None
    cpus: int | None
    disks: tuple[Disk, ...]


def read(worlds: Path = layout.GENERATIONS, backups: Path = layout.BACKUPS_FOLDER, meminfo: Path = MEMINFO) -> Reading:
    """The host's memory and CPUs, and the free space of the disks holding the worlds' data volumes,
    which Docker keeps beside the generations volume, and the backups folder. Folders on one disk make
    one entry."""
    return Reading(
        memory_b=_memory(meminfo), cpus=os.process_cpu_count(), disks=_disks({"worlds": worlds, "backups": backups})
    )


def shortfalls(limits: Iterable[Limits], reading: Reading) -> list[dict[str, object]]:
    """Each way the worlds' limits added up, or the disks' free space, fall short of the host, as
    contracts/control.status.schema.json names them: memory, cpus, then each disk."""
    asked = list(limits)
    found: list[dict[str, object]] = []
    memory_b = sum(limit.memory_b for limit in asked)
    if reading.memory_b is not None and memory_b > reading.memory_b:
        found.append({"kind": "memory", "asked": memory_b, "has": reading.memory_b})
    cpus = sum(limit.cpus for limit in asked)
    if reading.cpus is not None and cpus > reading.cpus:
        found.append({"kind": "cpus", "asked": cpus, "has": reading.cpus})
    found.extend(
        {"kind": "disk", "asked": MIN_FREE_B, "has": disk.free_b, "holds": list(disk.holds)}
        for disk in reading.disks
        if disk.free_b < MIN_FREE_B
    )
    return found


def _memory(meminfo: Path) -> int | None:
    try:
        for line in meminfo.read_text().splitlines():
            name, _, rest = line.partition(":")
            if name == "MemTotal":
                value, unit = rest.split()
                return int(value) * 1024 if unit == "kB" else None
    except (OSError, ValueError):
        return None
    return None


def _disks(folders: dict[str, Path]) -> tuple[Disk, ...]:
    """The free space of each disk the folders lie on, by what they hold."""
    held: dict[int, tuple[int, list[str]]] = {}
    for name, folder in folders.items():
        try:
            device = folder.stat().st_dev
            free = os.statvfs(folder)
        except OSError:
            continue
        held.setdefault(device, (free.f_bavail * free.f_frsize, []))[1].append(name)
    return tuple(Disk(free_b, tuple(names)) for free_b, names in held.values())
