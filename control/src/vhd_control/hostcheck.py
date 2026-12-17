"""The host check: what the manifest asks of the host, against what the host has (docs/architecture.md).

The control plane holds no Docker socket (G13), so it reads the host's memory and CPUs from its own
container: its Compose service sets no limit and no CPU set, so /proc/meminfo's MemTotal and the CPUs
its process may run on are the host's. Free disk it cannot see, so each world's runtime reports its own
(B1). What has no reading is not checked.
"""

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from vhd_control.manifest import Limits

MEMINFO = Path("/proc/meminfo")


@dataclass(frozen=True)
class Reading:
    """What the host has. None where it could not be read."""

    memory_b: int | None
    cpus: int | None


def read(meminfo: Path = MEMINFO) -> Reading:
    """The host's memory, and the CPUs this process may run on."""
    return Reading(memory_b=_memory(meminfo), cpus=os.process_cpu_count())


def shortfalls(limits: Iterable[Limits], reading: Reading) -> list[dict[str, object]]:
    """Each way the worlds' limits, added up, are more than the host has, as
    contracts/control.status.schema.json names them: memory, then cpus."""
    asked = list(limits)
    found: list[dict[str, object]] = []
    memory_b = sum(limit.memory_b for limit in asked)
    if reading.memory_b is not None and memory_b > reading.memory_b:
        found.append({"kind": "memory", "asked": memory_b, "has": reading.memory_b})
    cpus = sum(limit.cpus for limit in asked)
    if reading.cpus is not None and cpus > reading.cpus:
        found.append({"kind": "cpus", "asked": cpus, "has": reading.cpus})
    return found


def disk_shortfalls(reports: Mapping[str, Mapping[str, Any] | None]) -> list[dict[str, object]]:
    """Each disk a world's runtime reports with less free than the reserve it reports for that disk,
    by world. A world whose report is None, or lacks a disk's free bytes or its reserve, has no
    entry for it."""
    found: list[dict[str, object]] = []
    for world, report in sorted(reports.items()):
        disk = (report or {}).get("disk", {})
        for holds in ("data", "backups"):
            free, asked = disk.get(f"{holds}_free_b"), disk.get(f"{holds}_reserve_b")
            if free is not None and asked is not None and free < asked:
                found.append({"kind": "disk", "world": world, "holds": holds, "asked": asked, "has": free})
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
