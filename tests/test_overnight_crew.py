"""Tests for the overnight run's crew DONE/BLOCKED markers."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_overnight_core import FakeGit, _FakeEval, _FakeProvider, _make_runner, _scripted

from clk_harness.config import Paths
from clk_harness.orchestration.crew.state import task_dir
from clk_harness.orchestration.overnight import OvernightConfig, OvernightRun
from clk_harness.providers.base import AgentResponse

TASK_ID = "nightly-1"


def _crew_env(
    paths: Paths,
    monkeypatch: pytest.MonkeyPatch,
    task_id: str = TASK_ID,
    destination: Path | None = None,
) -> Path:
    directory = task_dir(paths, task_id)
    directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLK_TASK_ID", task_id)
    monkeypatch.setenv("CLK_CREW_DIR", str(destination if destination is not None else directory))
    return directory


def _run(paths: Paths, *, ok: bool = True, max_iterations: int = 5) -> OvernightRun:
    return OvernightRun(
        paths,
        OvernightConfig(run_name="nightly", max_iterations=max_iterations),
        runner=_make_runner(paths, _FakeProvider(_scripted(6))),
        evaluator=_FakeEval(ok=ok),
        git=FakeGit(),
    )


def test_abort_writes_blocked_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = Paths(tmp_path)
    directory = _crew_env(paths, monkeypatch)
    bad = [AgentResponse(ok=False, text="", error="invalid api key")] * 3
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="nightly", max_iterations=5),
        runner=_make_runner(paths, _FakeProvider(bad)),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
    )
    result = run.run(dry_run=True)
    assert result.status == "aborted"
    marker = directory / "BLOCKED"
    assert marker.exists()
    assert "invalid api key" not in marker.read_text(encoding="utf-8").lower()


def test_done_marker_has_end_state_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = Paths(tmp_path)
    directory = _crew_env(paths, monkeypatch)
    result = _run(paths, ok=True, max_iterations=1).run(dry_run=True)
    assert result.status == "complete"
    marker = directory / "DONE"
    assert marker.exists()
    text = marker.read_text(encoding="utf-8").strip()
    assert text == str(paths.state / "overnight" / "nightly" / "end-state.json")
    assert Path(text).exists()


def test_abort_marker_never_echoes_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A BLOCKED marker must not carry the abort reason (it can hold a host or token)."""
    paths = Paths(tmp_path)
    directory = _crew_env(paths, monkeypatch)
    bad = [AgentResponse(ok=False, text="", error="boom at http://internal.example:8080")] * 3
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="nightly", max_iterations=5),
        runner=_make_runner(paths, _FakeProvider(bad)),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
    )
    result = run.run(dry_run=True)
    assert result.status == "aborted"
    marker = directory / "BLOCKED"
    assert marker.exists()
    assert marker.read_text(encoding="utf-8").strip() == "overnight aborted"


def test_run_releases_slot_when_start_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A run that dies before the loop (dirty tree) must not keep its slot."""
    from clk_harness.orchestration.crew.worktrees import reserve_slot

    paths = Paths(tmp_path)
    monkeypatch.delenv("CLK_CREW_DIR", raising=False)
    monkeypatch.delenv("CLK_TASK_ID", raising=False)
    dirty = FakeGit(clean=False)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="nightly", max_iterations=1),
        runner=_make_runner(paths, _FakeProvider(_scripted(6))),
        evaluator=_FakeEval(ok=True),
        git=dirty,
    )
    assert reserve_slot(paths, "overnight-nightly", max_parallel=1) is True
    try:
        run.run(dry_run=True)
    except Exception:
        pass
    # The slot the run reserved must be gone even though no end state was written.
    from clk_harness.orchestration.crew.worktrees import reserve_slot as reserve_again
    assert reserve_again(paths, "overnight-nightly", max_parallel=1) is True


def test_standalone_run_writes_no_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLK_CREW_DIR", raising=False)
    monkeypatch.delenv("CLK_TASK_ID", raising=False)
    paths = Paths(tmp_path)
    result = _run(paths, ok=True, max_iterations=1).run(dry_run=True)
    assert result.status == "complete"
    assert not (paths.state / "crew").exists()


def test_invalid_crew_destination_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = Paths(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    monkeypatch.setenv("CLK_TASK_ID", TASK_ID)
    monkeypatch.setenv("CLK_CREW_DIR", str(outside))
    result = _run(paths, ok=True, max_iterations=1).run(dry_run=True)
    assert result.status == "complete"
    assert not (outside / "DONE").exists()
    assert not (paths.state / "crew").exists()

def test_two_overnight_runs_parallel_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two runs contend through the CLI/WebUI registration path, not a direct slot call."""
    from clk_harness.orchestration import overnight as overnight_mod
    from clk_harness.orchestration.crew.worktrees import release_slot

    paths = Paths(tmp_path)
    paths.config.mkdir(parents=True, exist_ok=True)
    (paths.config / "clk.config.json").write_text(
        '{"crew": {"max_parallel": 1}}', encoding="utf-8"
    )
    (paths.state / "overnight" / "a").mkdir(parents=True, exist_ok=True)
    (paths.state / "overnight" / "b").mkdir(parents=True, exist_ok=True)

    first = overnight_mod.register_overnight_crew_task(
        paths, run_name="a", objective="first", branch="overnight/a", worktree=""
    )
    second = overnight_mod.register_overnight_crew_task(
        paths, run_name="b", objective="second", branch="overnight/b", worktree=""
    )
    assert first == "overnight-a"
    assert second is None, "the crew cap must refuse the second run"
    release_slot(paths, "overnight-a")
    again = overnight_mod.register_overnight_crew_task(
        paths, run_name="b", objective="second", branch="overnight/b", worktree=""
    )
    assert again == "overnight-b"
    release_slot(paths, "overnight-b")


def test_idempotent_registration_returns_none_when_the_cap_is_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registered task whose slot was reclaimed must not run with no slot."""
    from clk_harness.orchestration import overnight as overnight_mod
    from clk_harness.orchestration.crew.state import create_task, crew_dir
    from clk_harness.orchestration.crew.worktrees import release_slot, reserve_slot

    paths = Paths(tmp_path)
    create_task(
        paths, "overnight-nightly", title="nightly", shape="overnight", branch="overnight/nightly"
    )
    # The task directory survives; its slot file is gone (reclaimed after 24 h).
    for name in ("x1", "x2", "x3"):
        assert reserve_slot(paths, name, max_parallel=3) is True

    admitted = overnight_mod.register_overnight_crew_task(
        paths, run_name="nightly", objective="x", branch="overnight/nightly", worktree=""
    )

    assert admitted is None
    assert not (crew_dir(paths) / "slots" / "overnight-nightly").exists()
    for name in ("x1", "x2", "x3"):
        release_slot(paths, name)


def test_bearings_lists_overnight_runs(tmp_path: Path) -> None:
    from clk_harness.orchestration.crew.digest import bearings
    from clk_harness.orchestration.crew.state import create_task

    paths = Paths(tmp_path)
    create_task(paths, "nightly-1", title="nightly overnight", shape="overnight", branch="overnight/nightly-1")
    b = bearings(paths)
    fleet_ids = [item["id"] for item in b.fleet]
    assert "nightly-1" in fleet_ids
    overnight = [item for item in b.fleet if item["id"] == "nightly-1"][0]
    assert overnight["shape"] == "overnight"


def test_assigned_crew_task_fallback_with_run_name(tmp_path: Path) -> None:
    """Test that assigned_crew_task finds task by run_name when no env vars are set."""
    from clk_harness.orchestration.crew.state import create_task
    from clk_harness.orchestration.overnight import assigned_crew_task

    paths = Paths(tmp_path)
    run_name = "nightly"
    task_id = f"overnight-{run_name}"

    # Register the task
    create_task(paths, task_id, title=f"overnight {run_name}", shape="overnight", branch=f"overnight/{run_name}")

    # Verify fallback works when no env vars are set
    result = assigned_crew_task(paths, run_name=run_name)
    assert result is not None
    assert result[0] == task_id
    assert result[1] == task_dir(paths, task_id)

    # Verify fallback doesn't work when run_name is empty
    result_no_name = assigned_crew_task(paths, run_name="")
    assert result_no_name is None


def test_assigned_crew_task_fails_without_env_or_run_name(tmp_path: Path) -> None:
    """Test that assigned_crew_task returns None when neither env vars nor run_name are provided."""
    from clk_harness.orchestration.overnight import assigned_crew_task

    paths = Paths(tmp_path)

    # Should return None when no env vars and no run_name
    result = assigned_crew_task(paths, run_name="")
    assert result is None


def test_failed_create_task_releases_the_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When create_task raises, the reserved slot must not be left behind."""
    from clk_harness.orchestration import overnight as overnight_mod
    from clk_harness.orchestration.crew import state as crew_state
    from clk_harness.orchestration.crew.state import crew_dir

    paths = Paths(tmp_path)

    def _boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(crew_state, "create_task", _boom)
    with pytest.raises(RuntimeError, match="store unavailable"):
        overnight_mod.register_overnight_crew_task(
            paths, run_name="nightly", objective="x", branch="b", worktree=""
        )
    assert not (crew_dir(paths) / "slots" / "overnight-nightly").exists()


def test_reserve_slot_runs_then_only_for_the_caller_that_creates_it(tmp_path: Path) -> None:
    """A repeated name must not run ``then`` twice, so one registration makes one task."""
    from clk_harness.orchestration.crew.worktrees import reserve_slot

    paths = Paths(tmp_path)
    calls: list[int] = []
    assert reserve_slot(paths, "overnight-nightly", max_parallel=1, then=lambda: calls.append(1)) is True
    assert reserve_slot(paths, "overnight-nightly", max_parallel=1, then=lambda: calls.append(2)) is True
    assert calls == [1]


def test_register_crew_task_creates_the_task_once_under_the_slot_lock(tmp_path: Path) -> None:
    """Two same-name registrations at once produce one task and one CREATED line."""
    import threading

    from clk_harness.orchestration import overnight as overnight_mod

    paths = Paths(tmp_path)
    results: list[object] = [None, None]

    def _run(i: int) -> None:
        results[i] = overnight_mod.register_overnight_crew_task(
            paths, run_name="nightly", objective="x", branch="overnight/nightly", worktree=""
        )

    threads = [threading.Thread(target=_run, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == ["overnight-nightly", "overnight-nightly"]
    log = (paths.state / "crew" / "overnight-nightly" / "status.log").read_text(encoding="utf-8")
    assert log.count("CREATED") == 1


def test_old_cleanup_cannot_release_replacement_slot(tmp_path: Path) -> None:
    from clk_harness.orchestration import overnight
    from clk_harness.orchestration.crew.worktrees import reserve_slot

    paths = Paths(tmp_path)
    for owner in ("first", "next"):
        overnight.start_overnight_task(paths, "repeat", owner, "work", None, False, lambda worker: None)
        if owner == "first":
            overnight.clear_active_run(paths, "repeat", owner)
    overnight.release_overnight_crew_task(paths, "repeat", "first")
    assert not reserve_slot(paths, "another", max_parallel=1)
    overnight.release_overnight_crew_task(paths, "repeat", "next")
    assert reserve_slot(paths, "another", max_parallel=1)


@pytest.mark.xfail(strict=True, reason="M12: policy blocked the pre-launch metadata refresh for a reused run name")
def test_launch_sees_new_objective_and_checkout_when_name_reused(tmp_path: Path) -> None:
    from clk_harness.orchestration import overnight
    from clk_harness.orchestration.crew.state import load_task

    paths = Paths(tmp_path)
    overnight.start_overnight_task(paths, "repeat", "first", "old", "old-branch", True,
                                   lambda worker: None, docker=True)
    overnight.clear_active_run(paths, "repeat", "first")

    def launch(worker: Paths) -> None:
        task = load_task(worker, "overnight-repeat")
        assert task is not None
        assert (task.title, task.branch, task.worktree) == ("new", "new-branch", "")

    overnight.start_overnight_task(paths, "repeat", "next", "new", "new-branch", False, launch)
