import os
from pathlib import Path

from vhd_control import hostcheck
from vhd_control.hostcheck import Reading, disk_shortfalls, shortfalls
from vhd_control.manifest import Limits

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


def test_each_disk_a_world_reports_short_of_its_reserve_is_named_with_its_world() -> None:
    reports = {
        "Meadowfold": {
            "disk": {"data_free_b": GIB - 1, "data_reserve_b": GIB, "backups_free_b": 3, "backups_reserve_b": 3}
        },
        "Ashwake": {
            "disk": {"data_free_b": 5 * GIB, "data_reserve_b": GIB, "backups_free_b": 0, "backups_reserve_b": 2 * GIB}
        },
    }
    assert disk_shortfalls(reports) == [
        {"kind": "disk", "world": "Ashwake", "holds": "backups", "asked": 2 * GIB, "has": 0},
        {"kind": "disk", "world": "Meadowfold", "holds": "data", "asked": GIB, "has": GIB - 1},
    ]


def test_a_disk_with_its_reserve_free_or_more_is_no_shortfall() -> None:
    disk = {"data_free_b": GIB, "data_reserve_b": GIB, "backups_free_b": 7, "backups_reserve_b": 5}
    assert disk_shortfalls({"Meadowfold": {"disk": disk}}) == []


def test_a_zero_reserve_is_never_short() -> None:
    assert disk_shortfalls({"Meadowfold": {"disk": {"data_free_b": 0, "data_reserve_b": 0}}}) == []


def test_a_world_with_no_report_or_no_reading_or_no_reserve_of_a_disk_has_no_entry_for_it() -> None:
    reports = {
        "Meadowfold": None,
        "Ashwake": {"state": "running"},
        "Dunmere": {"disk": {"data_free_b": 0, "data_reserve_b": GIB}},
        "Elderfen": {"disk": {"data_free_b": 0, "backups_free_b": 0}},
    }
    assert disk_shortfalls(reports) == [{"kind": "disk", "world": "Dunmere", "holds": "data", "asked": GIB, "has": 0}]
