import os
import re
from pathlib import Path

from vhd_control import hostcheck
from vhd_control.hostcheck import MIN_FREE_B, Disk, Reading, shortfalls
from vhd_control.manifest import Limits
from vhd_control.test_daemon import REPO

GIB = 2**30
ROOMY = Reading(memory_b=16 * GIB, cpus=4, disks=(Disk(100 * GIB, ("worlds", "backups")),))


def test_limits_the_host_has_room_for_are_no_shortfall() -> None:
    assert shortfalls([Limits(8 * GIB, 2), Limits(8 * GIB, 2)], ROOMY) == []


def test_limits_equal_to_what_the_host_has_are_no_shortfall() -> None:
    assert shortfalls([Limits(16 * GIB, 4)], ROOMY) == []
    assert shortfalls([], Reading(0, 0, (Disk(MIN_FREE_B, ("worlds",)),))) == []


def test_memory_added_up_beyond_the_hosts_is_a_shortfall() -> None:
    assert shortfalls([Limits(10 * GIB, 1), Limits(8 * GIB, 1)], ROOMY) == [
        {"kind": "memory", "asked": 18 * GIB, "has": 16 * GIB}
    ]


def test_cpus_added_up_beyond_the_hosts_are_a_shortfall() -> None:
    assert shortfalls([Limits(3 * GIB, 3), Limits(3 * GIB, 2)], ROOMY) == [{"kind": "cpus", "asked": 5, "has": 4}]


def test_free_disk_below_what_backups_keep_free_is_a_shortfall_for_each_disk() -> None:
    reading = Reading(16 * GIB, 4, (Disk(MIN_FREE_B - 1, ("worlds",)), Disk(50 * GIB, ("backups",))))
    assert shortfalls([], reading) == [
        {"kind": "disk", "asked": MIN_FREE_B, "has": MIN_FREE_B - 1, "holds": ["worlds"]}
    ]
    one = Reading(16 * GIB, 4, (Disk(0, ("worlds", "backups")),))
    assert shortfalls([], one) == [{"kind": "disk", "asked": MIN_FREE_B, "has": 0, "holds": ["worlds", "backups"]}]


def test_every_kind_of_shortfall_is_named_at_once() -> None:
    reading = Reading(2 * GIB, 1, (Disk(0, ("worlds", "backups")),))
    kinds = [found["kind"] for found in shortfalls([Limits(3 * GIB, 2)], reading)]
    assert kinds == ["memory", "cpus", "disk"]


def test_a_shortfall_clears_once_the_limits_ask_for_less() -> None:
    reading = Reading(8 * GIB, 2, ())
    assert len(shortfalls([Limits(6 * GIB, 2), Limits(6 * GIB, 2)], reading)) == 2
    assert shortfalls([Limits(4 * GIB, 1), Limits(4 * GIB, 1)], reading) == []


def test_what_the_host_does_not_say_is_not_checked() -> None:
    assert shortfalls([Limits(10**15, 10**6)], Reading(None, None, ())) == []


def test_the_host_memory_is_meminfos_memtotal(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       16384000 kB\nMemFree:         1000000 kB\n")
    reading = hostcheck.read(tmp_path, tmp_path, meminfo)
    assert reading.memory_b == 16384000 * 1024
    assert reading.cpus == os.process_cpu_count()


def test_meminfo_that_cannot_be_read_gives_no_memory(tmp_path: Path) -> None:
    assert hostcheck.read(tmp_path, tmp_path, tmp_path / "missing").memory_b is None
    odd = tmp_path / "meminfo"
    odd.write_text("MemTotal: lots\n")
    assert hostcheck.read(tmp_path, tmp_path, odd).memory_b is None
    odd.write_text("MemTotal: 1 MB\n")
    assert hostcheck.read(tmp_path, tmp_path, odd).memory_b is None


def test_folders_on_one_disk_make_one_entry_and_a_folder_that_is_missing_none(tmp_path: Path) -> None:
    (tmp_path / "backups").mkdir()
    (tmp_path / "meminfo").write_text("MemTotal: 1 kB\n")
    both = hostcheck.read(tmp_path, tmp_path / "backups", tmp_path / "meminfo")
    assert [disk.holds for disk in both.disks] == [("worlds", "backups")]
    free = os.statvfs(tmp_path)
    assert both.disks[0].free_b == free.f_bavail * free.f_frsize

    one = hostcheck.read(tmp_path, tmp_path / "missing", tmp_path / "meminfo")
    assert [disk.holds for disk in one.disks] == [("worlds",)]


def test_folders_on_two_disks_make_two_entries(tmp_path: Path) -> None:
    # /proc is never on the disk a temporary folder is on.
    two = hostcheck.read(tmp_path, Path("/proc"), tmp_path / "meminfo")
    assert [disk.holds for disk in two.disks] == [("worlds",), ("backups",)]


def test_the_free_disk_the_install_asks_for_is_what_a_runtime_keeps_free_for_a_backup() -> None:
    source = (REPO / "runtime/src/vhd_runtime/backups.py").read_text()
    reserve = re.search(r"^RESERVE = 1 << ([0-9]+)$", source, re.MULTILINE)
    assert reserve is not None
    assert MIN_FREE_B == 1 << int(reserve[1])
