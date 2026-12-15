import ast
import os
from pathlib import Path

from vhd_control import hostcheck
from vhd_control.hostcheck import BACKUPS_MIN_FREE_B, DATA_MIN_FREE_B, Reading, disk_shortfalls, shortfalls
from vhd_control.manifest import Limits
from vhd_control.test_daemon import REPO

GIB = 2**30
ROOMY = Reading(memory_b=16 * GIB, cpus=4)


def test_limits_the_host_has_room_for_are_no_shortfall() -> None:
    assert shortfalls([Limits(8 * GIB, 2), Limits(8 * GIB, 2)], ROOMY) == []


def test_limits_equal_to_what_the_host_has_are_no_shortfall() -> None:
    assert shortfalls([Limits(16 * GIB, 4)], ROOMY) == []


def test_memory_added_up_beyond_the_hosts_is_a_shortfall() -> None:
    assert shortfalls([Limits(10 * GIB, 1), Limits(8 * GIB, 1)], ROOMY) == [
        {"kind": "memory", "asked": 18 * GIB, "has": 16 * GIB}
    ]


def test_cpus_added_up_beyond_the_hosts_are_a_shortfall() -> None:
    assert shortfalls([Limits(3 * GIB, 3), Limits(3 * GIB, 2)], ROOMY) == [{"kind": "cpus", "asked": 5, "has": 4}]


def test_memory_and_cpus_are_both_named_at_once() -> None:
    kinds = [found["kind"] for found in shortfalls([Limits(3 * GIB, 2)], Reading(2 * GIB, 1))]
    assert kinds == ["memory", "cpus"]


def test_a_shortfall_clears_once_the_limits_ask_for_less() -> None:
    reading = Reading(8 * GIB, 2)
    assert len(shortfalls([Limits(6 * GIB, 2), Limits(6 * GIB, 2)], reading)) == 2
    assert shortfalls([Limits(4 * GIB, 1), Limits(4 * GIB, 1)], reading) == []


def test_what_the_host_does_not_say_is_not_checked() -> None:
    assert shortfalls([Limits(10**15, 10**6)], Reading(None, None)) == []


def test_the_host_memory_is_meminfos_memtotal(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       16384000 kB\nMemFree:         1000000 kB\n")
    reading = hostcheck.read(meminfo)
    assert reading.memory_b == 16384000 * 1024
    assert reading.cpus == os.process_cpu_count()


def test_meminfo_that_cannot_be_read_gives_no_memory(tmp_path: Path) -> None:
    assert hostcheck.read(tmp_path / "missing").memory_b is None
    odd = tmp_path / "meminfo"
    odd.write_text("MemTotal: lots\n")
    assert hostcheck.read(odd).memory_b is None
    odd.write_text("MemTotal: 1 MB\n")
    assert hostcheck.read(odd).memory_b is None


def test_each_disk_a_world_reports_short_is_named_with_its_world() -> None:
    reports = {
        "Meadowfold": {"disk": {"data_free_b": DATA_MIN_FREE_B - 1, "backups_free_b": BACKUPS_MIN_FREE_B}},
        "Ashwake": {"disk": {"data_free_b": 5 * GIB, "backups_free_b": 0}},
    }
    assert disk_shortfalls(reports) == [
        {"kind": "disk", "world": "Ashwake", "holds": "backups", "asked": BACKUPS_MIN_FREE_B, "has": 0},
        {"kind": "disk", "world": "Meadowfold", "holds": "data", "asked": DATA_MIN_FREE_B, "has": DATA_MIN_FREE_B - 1},
    ]


def test_disks_with_what_they_must_keep_free_or_more_are_no_shortfall() -> None:
    disk = {"data_free_b": DATA_MIN_FREE_B, "backups_free_b": BACKUPS_MIN_FREE_B}
    assert disk_shortfalls({"Meadowfold": {"disk": disk}}) == []


def test_a_world_with_no_report_or_no_reading_of_a_disk_has_no_entry_for_it() -> None:
    reports = {"Meadowfold": None, "Ashwake": {"state": "running"}, "Dunmere": {"disk": {"data_free_b": 0}}}
    assert disk_shortfalls(reports) == [
        {"kind": "disk", "world": "Dunmere", "holds": "data", "asked": DATA_MIN_FREE_B, "has": 0}
    ]


def _runtime_reserve() -> int:
    """The runtime's RESERVE, read from its source without importing it: a number, or 1 << n."""
    tree = ast.parse((REPO / "runtime/src/vhd_runtime/backups.py").read_text())
    values = [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and [target.id for target in node.targets if isinstance(target, ast.Name)] == ["RESERVE"]
    ]
    assert len(values) == 1, "backups.py must assign RESERVE once, at its top level"
    value = values[0]
    if isinstance(value, ast.Constant) and type(value.value) is int:
        return value.value
    if (
        isinstance(value, ast.BinOp)
        and isinstance(value.op, ast.LShift)
        and isinstance(value.left, ast.Constant)
        and isinstance(value.right, ast.Constant)
        and type(value.left.value) is int
        and type(value.right.value) is int
    ):
        return value.left.value << value.right.value
    raise AssertionError("RESERVE is neither a number nor `n << m`: teach this test its new shape")


def test_both_disk_thresholds_are_the_runtimes_reserve() -> None:
    # The runtime keeps RESERVE free on the backups folder for a backup and on the data volume for a
    # restore (restore.py), so each warning starts where the runtime refuses.
    reserve = _runtime_reserve()
    assert BACKUPS_MIN_FREE_B == reserve
    assert DATA_MIN_FREE_B == reserve
