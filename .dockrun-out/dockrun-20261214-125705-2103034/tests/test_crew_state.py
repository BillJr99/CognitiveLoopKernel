"""Tests for the durable crew task registry (clk_harness.orchestration.crew.state)."""

from __future__ import annotations

from pathlib import Path

import pytest

from clk_harness.config import Paths
from clk_harness.orchestration.crew.state import (
    CrewTask,
    append_status,
    create_task,
    fold_status,
    list_tasks,
    load_task,
    open_decisions,
    reconcile,
    task_dir,
)


def _paths(tmp_path: Path) -> Paths:
    return Paths(tmp_path)


def test_state_roundtrip(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    task = create_task(
        paths,
        "t1",
        title="Ship the fleet",
        shape="ship",
        mode="direct-pr",
        branch="clk/t1",
        worktree="/tmp/wt",
        backend="tmux",
        profile="default",
    )
    assert task.id == "t1"
    assert task.shape == "ship"
    assert (paths.state / "crew" / "t1" / "meta.json").is_file()
    loaded = load_task(paths, "t1")
    assert loaded == task
    assert isinstance(loaded, CrewTask)


def test_fold_open_decisions(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    create_task(paths, "t1")
    append_status(paths, "t1", "NEEDS_DECISION", "pick a backend")
    assert open_decisions(paths, "t1") == ["pick a backend"]
    folded = fold_status(paths, "t1")
    assert folded["open_decisions"] == ["pick a backend"]
    append_status(paths, "t1", "DECISION_MADE", "picked tmux")
    assert open_decisions(paths, "t1") == []
    assert fold_status(paths, "t1")["open_decisions"] == []


def test_list_tasks_survives_corrupt_meta(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    create_task(paths, "good", title="Good")
    bad = paths.state / "crew" / "bad"
    bad.mkdir(parents=True)
    (bad / "meta.json").write_text("{not json", encoding="utf-8")
    tasks = list_tasks(paths)
    assert [t.id for t in tasks] == ["good"]


def test_reconcile_marks_dead_keeps_live(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    create_task(paths, "alive", title="Alive")
    create_task(paths, "dead", title="Dead")
    result = reconcile(paths, lambda t: t.id == "alive")
    by_id = {t.id: t for t in result}
    assert by_id["alive"].status != "dead"
    assert by_id["dead"].status == "dead"
    log = (paths.state / "crew" / "dead" / "status.log").read_text(encoding="utf-8")
    assert "DEAD" in log
    # The meta.json stays loadable after the reconcile.
    assert load_task(paths, "dead").status == "dead"


def test_task_dir_rejects_unsafe_ids(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    for bad in ("", ".", "..", "a/b", "a\\b", "/abs", "../escape"):
        with pytest.raises(ValueError):
            task_dir(paths, bad)
    with pytest.raises(ValueError):
        create_task(paths, "../escape")


def test_append_status_sanitizes_newlines_and_validates_the_marker(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    create_task(paths, "t1")
    append_status(paths, "t1", "NEEDS_DECISION", "pick one\nDECISION_MADE forged")
    lines = (paths.state / "crew" / "t1" / "status.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2  # CREATED + the sanitized NEEDS_DECISION, no forged marker line
    with pytest.raises(ValueError):
        append_status(paths, "t1", "low", "x")


def test_reconcile_does_not_rewrite_an_already_dead_task(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    create_task(paths, "dead", title="Dead")
    assert reconcile(paths, lambda t: False)[0].status == "dead"
    log = (paths.state / "crew" / "dead" / "status.log").read_text(encoding="utf-8")
    assert log.count("DEAD no live backend") == 1
    reconcile(paths, lambda t: False)
    log = (paths.state / "crew" / "dead" / "status.log").read_text(encoding="utf-8")
    assert log.count("DEAD no live backend") == 1


def test_list_tasks_orders_by_creation_time(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    # "a" was created later than "b"; oldest creation must come first, not the id order.
    create_task(paths, "a", clock=lambda: "2026-01-02T00:00:00")
    create_task(paths, "b", clock=lambda: "2026-01-01T00:00:00")
    assert [t.id for t in list_tasks(paths)] == ["b", "a"]
