"""Tests for the JSONL activity log in clk_harness/utils/activity_log.py."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from clk_harness.config import Paths
from clk_harness.utils import activity_log
from clk_harness.utils.activity_log import close_all, log_event


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    close_all()
    yield Paths(root=tmp_path)
    close_all()


def _lines(paths: Paths) -> list[str]:
    target = paths.logs / "activity.jsonl"
    return target.read_text(encoding="utf-8").splitlines()


def _records(paths: Paths) -> list[dict]:
    return [json.loads(line) for line in _lines(paths)]


def test_log_event_writes_one_json_line(paths: Paths) -> None:
    log_event(paths, "agent_dispatch", objective="build", iteration=2)
    lines = _lines(paths)
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["event"] == "agent_dispatch"
    assert record["objective"] == "build"
    assert record["iteration"] == 2
    assert "ts" in record


def test_log_event_appends_in_order(paths: Paths) -> None:
    log_event(paths, "first")
    log_event(paths, "second")
    assert [record["event"] for record in _records(paths)] == ["first", "second"]


def test_log_event_creates_logs_directory(paths: Paths) -> None:
    assert not paths.logs.exists()
    log_event(paths, "boot")
    assert (paths.logs / "activity.jsonl").exists()


def test_log_event_stringifies_unserializable_fields(paths: Paths) -> None:
    log_event(paths, "action_applied", path=Path("/tmp/report.md"))
    record = _records(paths)[0]
    assert record["path"] == str(Path("/tmp/report.md"))


def test_log_event_with_none_paths_is_a_noop() -> None:
    log_event(None, "ignored")  # must not raise


def test_close_all_closes_cached_handles(paths: Paths) -> None:
    log_event(paths, "one")
    handle = activity_log._HANDLES[str(paths.logs / "activity.jsonl")]
    close_all()
    assert handle.closed
    assert activity_log._HANDLES == {}


def test_log_event_reopens_after_close_all(paths: Paths) -> None:
    log_event(paths, "one")
    close_all()
    log_event(paths, "two")
    assert [record["event"] for record in _records(paths)] == ["one", "two"]
