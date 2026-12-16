"""Red-first regression tests for clk-firstmate-s21 delta review round 7 (M1 to M4)."""

from __future__ import annotations

import json
import threading
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List

import pytest

from clk_harness import cli
from clk_harness.config import Paths
from clk_harness.orchestration import overnight as ov_mod
from clk_harness.orchestration import sandbox
from clk_harness.orchestration.overnight import (
    ACTIVE_RUN_FILE,
    RUNS_DIRNAME,
    OvernightAlreadyRunningError,
    get_active_run_id,
    run_serialized_start,
)


def _ws(root: Path) -> Paths:
    paths = Paths(root=root / "ws-r7")
    for d in (paths.config, paths.state, paths.logs):
        d.mkdir(parents=True, exist_ok=True)
    return paths


def _run_dir(paths: Paths) -> Path:
    d = paths.state / RUNS_DIRNAME / "nightly"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _args(run_id: Any = None, objective: str = "new task") -> Namespace:
    return Namespace(
        objective=objective, resume=None, run_name="nightly", run_id=run_id,
        max_iterations=1, max_tokens=1000, max_hours=1.0,
        worktree=False, push=False, allow_unsandboxed=True,
    )


class _FakeRun:
    ran = 0

    def __init__(self, p: Paths, cfg: Any, **kw: Any) -> None:
        pass

    def run(self) -> Any:
        type(self).ran += 1
        return SimpleNamespace(status="complete", reason="done", branch="b", iterations=1, tokens=1)

    def summary(self) -> str:
        return "ok"


@pytest.fixture()
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = _ws(tmp_path)
    created: List[str] = []
    _FakeRun.ran = 0
    monkeypatch.setattr(cli, "project_paths", lambda: paths)
    monkeypatch.setattr(cli, "_ensure_initialized", lambda p: True)
    monkeypatch.setattr(sandbox, "in_container", lambda **kw: True)
    monkeypatch.setattr(sandbox, "require_container", lambda **kw: None)
    monkeypatch.setattr(cli, "_make_runner", lambda p: created.append("runner") or object())
    monkeypatch.setattr(cli, "_make_evaluator", lambda p: object())
    monkeypatch.setattr(ov_mod, "OvernightRun", _FakeRun)
    return paths, created


def _seed_busy(paths: Paths) -> Path:
    """A running task: its idea, brief, a pending STOP and an ACTIVE marker."""
    (paths.state / "idea.json").write_text(json.dumps({"statement": "running task"}), encoding="utf-8")
    (paths.state / "system_brief.md").write_text("running brief", encoding="utf-8")
    rd = _run_dir(paths)
    (rd / ACTIVE_RUN_FILE).write_text("busyid\n", encoding="utf-8")
    (rd / "STOP").write_text("force\n", encoding="utf-8")
    return rd


def _assert_untouched(paths: Paths, rd: Path) -> None:
    assert json.loads((paths.state / "idea.json").read_text())["statement"] == "running task"
    assert (paths.state / "system_brief.md").read_text() == "running brief"
    assert (rd / "STOP").read_text() == "force\n"
    assert (rd / ACTIVE_RUN_FILE).read_text().strip() == "busyid"


def test_m1_busy_direct_cli_start_leaves_idea_and_brief_unchanged(cli_env) -> None:
    paths, created = cli_env
    rd = _seed_busy(paths)
    assert cli.cmd_overnight(_args()) == 2
    _assert_untouched(paths, rd)
    assert created == []


def test_m2_unrelated_run_id_is_rejected_without_side_effects(cli_env) -> None:
    paths, created = cli_env
    rd = _seed_busy(paths)
    assert cli.cmd_overnight(_args(run_id="unrelated")) == 2
    _assert_untouched(paths, rd)
    assert created == []


def test_m2_run_id_without_any_reservation_is_rejected(cli_env) -> None:
    paths, created = cli_env
    (paths.state / "idea.json").write_text(json.dumps({"statement": "running task"}), encoding="utf-8")
    assert cli.cmd_overnight(_args(run_id="forged")) == 2
    assert json.loads((paths.state / "idea.json").read_text())["statement"] == "running task"
    assert created == [] and _FakeRun.ran == 0


def test_m3_active_is_published_before_launch_and_rolled_back_on_failure(tmp_path: Path) -> None:
    paths = _ws(tmp_path)
    rd = _run_dir(paths)
    (rd / "STOP").write_text("force\n", encoding="utf-8")
    seen: List[Any] = []

    def launch() -> None:
        seen.append(get_active_run_id(paths, "nightly"))
        raise RuntimeError("launch failed")

    with pytest.raises(RuntimeError):
        run_serialized_start(paths, "nightly", "rid1", launch)
    assert seen == ["rid1"], "ACTIVE must exist before the worker can start"
    assert get_active_run_id(paths, "nightly") is None, "failed launch must roll ACTIVE back"
    assert (rd / "STOP").read_text() == "force\n"


def test_m3_active_write_error_does_not_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _ws(tmp_path)
    rd = _run_dir(paths)
    (rd / "STOP").write_text("stale\n", encoding="utf-8")
    orig = Path.write_text

    def bad_write(self: Path, *a: Any, **k: Any) -> int:
        if self.name == ACTIVE_RUN_FILE:
            raise OSError("ACTIVE unwritable")
        return orig(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", bad_write)
    launched: List[bool] = []
    with pytest.raises(OSError):
        run_serialized_start(paths, "nightly", "rid2", lambda: launched.append(True))
    assert launched == []
    assert (rd / "STOP").read_text() == "stale\n"


def test_m3_fast_worker_cleanup_inside_launch_leaves_no_marker(tmp_path: Path) -> None:
    paths = _ws(tmp_path)
    _run_dir(paths)

    workers: List[threading.Thread] = []

    def launch() -> None:
        # The worker finishes at once, but its cleanup waits for the start lock.
        t = threading.Thread(target=ov_mod.clear_active_run, args=(paths, "nightly", "rid3"))
        t.start()
        workers.append(t)

    run_serialized_start(paths, "nightly", "rid3", launch)
    workers[0].join(timeout=10)
    assert get_active_run_id(paths, "nightly") is None


def test_m4_capture_failure_clears_reservation_and_retry_works(
    cli_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, created = cli_env
    rd = _run_dir(paths)
    run_serialized_start(paths, "nightly", "child1", lambda: None)  # parent reservation

    def boom(p: Paths, objective: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(cli, "_capture_idea", boom)
    assert cli.cmd_overnight(_args(run_id="child1")) == 2
    assert not (rd / ACTIVE_RUN_FILE).exists(), "failed child setup must release ACTIVE"

    monkeypatch.undo()
    monkeypatch.setattr(cli, "project_paths", lambda: paths)
    monkeypatch.setattr(cli, "_ensure_initialized", lambda p: True)
    monkeypatch.setattr(sandbox, "in_container", lambda **kw: True)
    monkeypatch.setattr(sandbox, "require_container", lambda **kw: None)
    monkeypatch.setattr(cli, "_make_runner", lambda p: object())
    monkeypatch.setattr(cli, "_make_evaluator", lambda p: object())
    monkeypatch.setattr(ov_mod, "OvernightRun", _FakeRun)
    assert cli.cmd_overnight(_args()) == 0, "same-name retry after failed capture must start"


def test_m4_self_reserved_capture_failure_clears_reservation(
    cli_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, _ = cli_env
    monkeypatch.setattr(cli, "_capture_idea", lambda p, o: (_ for _ in ()).throw(OSError("full")))
    assert cli.cmd_overnight(_args()) == 2
    assert get_active_run_id(paths, "nightly") is None


def test_overlap_error_type_still_raised(tmp_path: Path) -> None:
    paths = _ws(tmp_path)
    run_serialized_start(paths, "nightly", "a", lambda: None)
    with pytest.raises(OvernightAlreadyRunningError):
        run_serialized_start(paths, "nightly", "b", lambda: None)
