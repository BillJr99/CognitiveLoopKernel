"""Tests for the done/blocked marker protocol (clk_harness.orchestration.crew.markers)."""

from __future__ import annotations

import os
from pathlib import Path

from clk_harness.config import Paths
from clk_harness.orchestration.crew import markers
from clk_harness.orchestration.crew.markers import (
    HEARTBEAT,
    MARKER_NAMES,
    heartbeat,
    instructions_text,
    read_marker,
    task_dir,
    touch,
    write_marker,
)
from clk_harness.orchestration.crew.state import CrewTask, create_task


def _paths(tmp_path: Path) -> Paths:
    return Paths(tmp_path)


def _task(paths: Paths) -> CrewTask:
    return create_task(paths, "t1", title="Ship the markers")


def test_done_marker_wins_over_older_blocked(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _task(paths)
    write_marker(paths, "t1", "BLOCKED", "waiting on a review")
    write_marker(paths, "t1", "DONE", "shipped")
    old = 1_700_000_000
    os.utime(task_dir(paths, "t1") / "BLOCKED", (old, old))
    os.utime(task_dir(paths, "t1") / "DONE", (old + 60, old + 60))
    found = read_marker(paths, "t1")
    assert found is not None
    assert found.name == "DONE"
    assert found.reason == "shipped"


def test_blocked_marker_wins_when_it_is_newest(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _task(paths)
    write_marker(paths, "t1", "DONE", "shipped")
    write_marker(paths, "t1", "BLOCKED", "regressed in review")
    old = 1_700_000_000
    os.utime(task_dir(paths, "t1") / "DONE", (old, old))
    os.utime(task_dir(paths, "t1") / "BLOCKED", (old + 60, old + 60))
    found = read_marker(paths, "t1")
    assert found is not None
    assert found.name == "BLOCKED"
    assert found.reason == "regressed in review"


def test_needs_decision_splits_reason_and_detail(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _task(paths)
    write_marker(paths, "t1", "NEEDS_DECISION", "pick a backend\ntmux or pie?")
    found = read_marker(paths, "t1")
    assert found is not None
    assert found.name == "NEEDS_DECISION"
    assert found.reason == "pick a backend"
    assert found.detail == "tmux or pie?"


def test_read_marker_empty_when_no_markers(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _task(paths)
    assert read_marker(paths, "t1") is None


def test_read_marker_appends_to_status_log(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _task(paths)
    write_marker(paths, "t1", "DONE", "shipped")
    read_marker(paths, "t1")
    log = (task_dir(paths, "t1") / "status.log").read_text(encoding="utf-8")
    assert "DONE" in log
    assert "shipped" in log


def test_read_marker_twice_appends_once(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _task(paths)
    write_marker(paths, "t1", "DONE", "shipped")
    read_marker(paths, "t1")
    read_marker(paths, "t1")
    lines = (task_dir(paths, "t1") / "status.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2  # CREATED plus a single DONE
    assert lines[1].split(None, 2)[1] == "DONE"


def test_read_marker_appends_when_note_changes(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _task(paths)
    write_marker(paths, "t1", "DONE", "shipped v1")
    read_marker(paths, "t1")
    write_marker(paths, "t1", "DONE", "shipped v2")
    read_marker(paths, "t1")
    lines = (task_dir(paths, "t1") / "status.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3  # CREATED plus one line per changed note
    assert lines[2].endswith("shipped v2")


def test_read_marker_twice_with_indented_reason_appends_once(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _task(paths)
    write_marker(paths, "t1", "BLOCKED", "  waiting")
    read_marker(paths, "t1")
    read_marker(paths, "t1")
    lines = (task_dir(paths, "t1") / "status.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2  # CREATED plus a single BLOCKED


def test_read_marker_twice_with_blank_first_line_appends_once(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _task(paths)
    write_marker(paths, "t1", "NEEDS_DECISION", "\nx marks the spot")
    read_marker(paths, "t1")
    read_marker(paths, "t1")
    lines = (task_dir(paths, "t1") / "status.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2  # CREATED plus a single NEEDS_DECISION


def test_write_marker_removes_tmp_on_replace_failure(tmp_path: Path, monkeypatch) -> None:
    paths = _paths(tmp_path)
    _task(paths)

    def fail_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail_replace)
    try:
        write_marker(paths, "t1", "BLOCKED", "waiting")
    except OSError:
        pass
    leftovers = [
        p for p in task_dir(paths, "t1").iterdir()
        if p.suffix == ".tmp" or p.name.startswith(".BLOCKED")
    ]
    assert leftovers == []


def test_neutral_operator_wording_in_markers(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths)
    assert "call from the operator" in instructions_text(task)
    assert "call from the operator" in (markers.__doc__ or "")


def test_marker_atomic_write(tmp_path: Path, monkeypatch) -> None:
    paths = _paths(tmp_path)
    _task(paths)
    calls: list = []
    real_replace = os.replace

    def spy_replace(src, dst):
        calls.append((str(src), str(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    write_marker(paths, "t1", "BLOCKED", "waiting")
    assert len(calls) == 1
    src, dst = calls[0]
    assert Path(src).parent == Path(dst).parent
    assert Path(dst).name == "BLOCKED"
    assert Path(src).name != "BLOCKED"
    assert (task_dir(paths, "t1") / "BLOCKED").read_text(encoding="utf-8") == "waiting"
    leftovers = [
        p for p in task_dir(paths, "t1").iterdir()
        if p.suffix == ".tmp" or p.name.startswith(".BLOCKED")
    ]
    assert leftovers == []


def test_marker_atomic_write_leaves_no_partial_on_failure(tmp_path: Path, monkeypatch) -> None:
    paths = _paths(tmp_path)
    _task(paths)

    def fail_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail_replace)
    try:
        write_marker(paths, "t1", "BLOCKED", "waiting")
    except OSError:
        pass
    assert not (task_dir(paths, "t1") / "BLOCKED").exists()


def test_heartbeat_touches_heartbeat_file(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _task(paths)
    assert not (task_dir(paths, "t1") / HEARTBEAT).exists()
    heartbeat(paths, "t1")
    assert (task_dir(paths, "t1") / HEARTBEAT).exists()
    touch(paths, "t1", HEARTBEAT)
    assert (task_dir(paths, "t1") / HEARTBEAT).exists()


def test_instructions_text_names_every_marker_path(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = _task(paths)
    text = instructions_text(task)
    for name in (*MARKER_NAMES, HEARTBEAT):
        assert name in text, f"instructions must name {name}"
    assert "t1" in text
