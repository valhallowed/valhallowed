from pathlib import Path

import pytest

from vhd_control import logs


def write(path: Path, *lines: str) -> None:
    path.write_bytes("".join(f"{line}\n" for line in lines).encode())


def test_the_newest_lines_come_oldest_first(tmp_path: Path) -> None:
    write(tmp_path / "child.log", *(f"event {n}" for n in range(10)))

    assert logs.newest(tmp_path / "child.log", 3) == ["event 7", "event 8", "event 9"]
    assert logs.newest(tmp_path / "child.log", 100) == [f"event {n}" for n in range(10)]


def test_lines_span_the_file_before_the_current_one(tmp_path: Path) -> None:
    write(tmp_path / "child.log.1", "old 1", "old 2", "old 3")
    write(tmp_path / "child.log", "new 1", "new 2")

    assert logs.newest(tmp_path / "child.log", 4) == ["old 2", "old 3", "new 1", "new 2"]
    assert logs.newest(tmp_path / "child.log", 2) == ["new 1", "new 2"]


def test_a_log_not_written_yet_has_no_lines(tmp_path: Path) -> None:
    assert logs.newest(tmp_path / "child.log", 10) == []
    (tmp_path / "child.log").write_bytes(b"")
    assert logs.newest(tmp_path / "child.log", 10) == []


def test_a_line_still_being_written_is_read_as_it_stands(tmp_path: Path) -> None:
    (tmp_path / "child.log").write_bytes(b"whole\nhalf")

    assert logs.newest(tmp_path / "child.log", 2) == ["whole", "half"]


def test_a_line_is_cut_at_its_bound_and_its_control_characters_replaced(tmp_path: Path) -> None:
    (tmp_path / "child.log").write_bytes(
        b"x" * (logs.LINE_MAX + 5) + b"\n" + b"tab\tkept, escape \x1b[2J, csi \xc2\x9b2J, bad \xff\r\n"
    )

    long, short = logs.newest(tmp_path / "child.log", 2)
    assert long == "x" * logs.LINE_MAX + " [cut]"
    assert short == "tab\tkept, escape ?[2J, csi ?2J, bad �"


def test_lines_are_read_back_across_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(logs, "BLOCK", 7)
    write(tmp_path / "child.log", *(f"event {n:03d}" for n in range(50)))

    assert logs.newest(tmp_path / "child.log", 5) == [f"event {n:03d}" for n in range(45, 50)]


def test_a_scan_reads_no_more_than_its_bound_and_leaves_out_a_line_it_reached_in_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logs, "SCAN_MAX_BYTES", 15)
    write(tmp_path / "child.log", "a" * 40, "bbbbbbbbbb", "cccccccccc")

    # The scan stops 15 bytes from the end, inside b's line: that part is not a line.
    assert logs.newest(tmp_path / "child.log", 3) == ["cccccccccc"]


def test_a_line_ending_in_a_carriage_return_loses_it(tmp_path: Path) -> None:
    (tmp_path / "child.log").write_bytes(b"one\r\ntwo\r\n")

    assert logs.newest(tmp_path / "child.log", 5) == ["one", "two"]


def test_a_log_just_rotated_is_read_from_the_file_before(tmp_path: Path) -> None:
    write(tmp_path / "child.log.1", "old 1", "old 2")

    assert logs.newest(tmp_path / "child.log", 5) == ["old 1", "old 2"]


def test_a_reply_leaves_out_the_oldest_lines_past_its_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(logs, "REPLY_MAX_BYTES", 20)
    write(tmp_path / "child.log", "aaaaaaaa", "ééééé", "cccccccc")

    # The é's take two bytes each: 8 + 10 fit, and the oldest line would pass 20.
    assert logs.newest(tmp_path / "child.log", 3) == ["ééééé", "cccccccc"]
