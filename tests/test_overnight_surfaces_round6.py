"""Red-first regression tests for clk-firstmate-s21 delta review round 6 (M1, M4, overlap/STOP)."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import HTTPException

from clk_harness import cli
from clk_harness.config import Paths
from clk_harness.orchestration import overnight as ov_mod
from clk_harness.orchestration import sandbox, sandbox_launcher
from clk_harness.orchestration.overnight import RUNS_DIRNAME
from clk_harness.tui.commands import Worker
from clk_harness.webui_api import overnight as ov_api


def _make_workspace(root: Path, ws_id: str = "ws-r6") -> Paths:
    ws = root / ws_id
    paths = Paths(root=ws)
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.state.mkdir(parents=True, exist_ok=True)
    paths.logs.mkdir(parents=True, exist_ok=True)
    return paths


def test_m1_idea_json_failure_raises_and_aborts_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_workspace(tmp_path)
    (paths.state / "idea.json").write_text(
        json.dumps({"title": "old", "statement": "old task"}), encoding="utf-8"
    )
    orig_open = os.open

    def fail_idea_open(path: Any, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
        if str(path).endswith("idea.json.tmp"):
            raise OSError("disk full on idea.json")
        return orig_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", fail_idea_open)
    with pytest.raises(OSError, match="disk full on idea.json"):
        cli._capture_idea(paths, "new task")
    assert not (paths.state / "system_brief.md").exists()

    monkeypatch.setattr(ov_api, "_require_workspace", lambda wid: paths)
    monkeypatch.setattr(ov_api.sandbox, "in_container", lambda **kw: True)
    launched: List[bool] = []
    monkeypatch.setattr(threading.Thread, "start", lambda self: launched.append(True))

    req = ov_api.OvernightStartRequest(objective="new task", allow_unsandboxed=True)
    with pytest.raises(HTTPException):
        asyncio.run(ov_api.start_overnight("ws-r6", req))
    assert launched == [], "REST worker must not launch when idea.json write fails"


def test_m1_cli_aborts_before_runner_on_idea_json_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_workspace(tmp_path)
    monkeypatch.setattr(cli, "project_paths", lambda: paths)
    monkeypatch.setattr(cli, "_ensure_initialized", lambda p: True)
    monkeypatch.setattr(sandbox, "in_container", lambda **kw: True)
    monkeypatch.setattr(sandbox, "require_container", lambda **kw: None)

    orig_open = os.open

    def fail_idea_open(path: Any, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
        if str(path).endswith("idea.json.tmp"):
            raise OSError("idea.json unwritable")
        return orig_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", fail_idea_open)
    created: List[str] = []
    monkeypatch.setattr(cli, "_make_runner", lambda p: created.append("runner"))
    monkeypatch.setattr(ov_mod, "OvernightRun", lambda *a, **k: created.append("run"))

    args = Namespace(
        objective="new task",
        resume=None,
        run_name="nightly",
        run_id=None,
        max_iterations=1,
        max_tokens=1000,
        max_hours=1.0,
        worktree=False,
        push=False,
        allow_unsandboxed=True,
    )
    rc = cli.cmd_overnight(args)
    assert rc != 0, "CLI must abort when idea.json write fails"
    assert created == [], f"CLI must not create runner/OvernightRun on idea.json failure: {created}"


def test_m1_cli_aborts_before_runner_on_system_brief_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_workspace(tmp_path)
    monkeypatch.setattr(cli, "project_paths", lambda: paths)
    monkeypatch.setattr(cli, "_ensure_initialized", lambda p: True)
    monkeypatch.setattr(sandbox, "in_container", lambda **kw: True)
    monkeypatch.setattr(sandbox, "require_container", lambda **kw: None)

    orig_write_text = Path.write_text

    def fail_brief(self: Path, *args: Any, **kwargs: Any) -> int:
        if self.name == "system_brief.md":
            raise OSError("system_brief.md unwritable")
        return orig_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_brief)
    created: List[str] = []
    monkeypatch.setattr(cli, "_make_runner", lambda p: created.append("runner"))
    monkeypatch.setattr(ov_mod, "OvernightRun", lambda *a, **k: created.append("run"))

    args = Namespace(
        objective="new task",
        resume=None,
        run_name="nightly",
        run_id=None,
        max_iterations=1,
        max_tokens=1000,
        max_hours=1.0,
        worktree=False,
        push=False,
        allow_unsandboxed=True,
    )
    rc = cli.cmd_overnight(args)
    assert rc != 0, "CLI must abort when system_brief.md write fails"
    assert created == [], f"CLI must not create runner/OvernightRun on brief failure: {created}"


def test_m4_tui_stop_then_same_name_start_retires_stale_stop_and_preserves_post_accept_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_workspace(tmp_path)
    logs: List[str] = []
    state = SimpleNamespace(
        add_log=lambda msg, level="INFO": logs.append(f"{level}:{msg}"),
        set_phase=lambda phase, busy=False: None,
    )
    disp = object.__new__(Worker)
    disp.paths = paths
    disp.state = state
    disp.clk_cfg = {}

    # 1. TUI stop leaves a STOP marker behind.
    disp._do_overnight({"action": "stop", "run_name": "nightly"})
    stop_file = paths.state / RUNS_DIRNAME / "nightly" / "STOP"
    assert stop_file.is_file()

    # 2. TUI start with the same name must retire that stale STOP and pass --run-id.
    launched_argvs: List[List[str]] = []

    def fake_launch(runner: Any, cfg: Any, root: str, *, argv: List[str], log_path: str) -> Any:
        launched_argvs.append(list(argv))
        return SimpleNamespace(pid=4321)

    monkeypatch.setattr(sandbox_launcher, "launch_background", fake_launch)
    disp._do_overnight({"action": "start", "objective": "ship fix", "run_name": "nightly"})
    assert not stop_file.exists(), "TUI start must retire stale STOP from prior run"
    assert len(launched_argvs) == 1
    assert "--run-id" in launched_argvs[0], f"TUI start must pass --run-id to child: {launched_argvs[0]}"
    run_id = launched_argvs[0][launched_argvs[0].index("--run-id") + 1]

    # 3. A stop arriving between acceptance and child startup must be preserved by the child CLI.
    disp._do_overnight({"action": "stop", "run_name": "nightly"})
    assert stop_file.is_file()

    seen_stop_at_run: List[bool] = []

    class _FakeRun:
        def __init__(self, p: Paths, cfg: Any, **kwargs: Any) -> None:
            self._p = p
            self._cfg = cfg

        def run(self) -> Any:
            seen_stop_at_run.append((self._p.state / RUNS_DIRNAME / self._cfg.run_name / "STOP").is_file())
            return SimpleNamespace(status="complete", reason="stopped", branch="b", iterations=0, tokens=0)

        def summary(self) -> str:
            return "ok"

    monkeypatch.setattr(cli, "project_paths", lambda: paths)
    monkeypatch.setattr(cli, "_ensure_initialized", lambda p: True)
    monkeypatch.setattr(sandbox, "in_container", lambda **kw: True)
    monkeypatch.setattr(sandbox, "require_container", lambda **kw: None)
    monkeypatch.setattr(cli, "_make_runner", lambda p: object())
    monkeypatch.setattr(cli, "_make_evaluator", lambda p: object())
    monkeypatch.setattr(ov_mod, "OvernightRun", _FakeRun)

    child_args = Namespace(
        objective="ship fix",
        resume=None,
        run_name="nightly",
        run_id=run_id,
        max_iterations=1,
        max_tokens=1000,
        max_hours=1.0,
        worktree=False,
        push=False,
        allow_unsandboxed=True,
    )
    assert cli.cmd_overnight(child_args) == 0
    assert seen_stop_at_run == [True], "child CLI with --run-id must preserve post-acceptance STOP"


def test_m4_cli_direct_start_retires_stale_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_workspace(tmp_path)
    run_dir = paths.state / RUNS_DIRNAME / "nightly"
    run_dir.mkdir(parents=True, exist_ok=True)
    stop_file = run_dir / "STOP"
    stop_file.write_text("stop\n", encoding="utf-8")

    seen_stop_at_run: List[bool] = []

    class _FakeRun:
        def __init__(self, p: Paths, cfg: Any, **kwargs: Any) -> None:
            self._p = p
            self._cfg = cfg

        def run(self) -> Any:
            seen_stop_at_run.append((self._p.state / RUNS_DIRNAME / self._cfg.run_name / "STOP").is_file())
            return SimpleNamespace(status="complete", reason="done", branch="b", iterations=1, tokens=10)

        def summary(self) -> str:
            return "ok"

    monkeypatch.setattr(cli, "project_paths", lambda: paths)
    monkeypatch.setattr(cli, "_ensure_initialized", lambda p: True)
    monkeypatch.setattr(sandbox, "in_container", lambda **kw: True)
    monkeypatch.setattr(sandbox, "require_container", lambda **kw: None)
    monkeypatch.setattr(cli, "_make_runner", lambda p: object())
    monkeypatch.setattr(cli, "_make_evaluator", lambda p: object())
    monkeypatch.setattr(ov_mod, "OvernightRun", _FakeRun)

    args = Namespace(
        objective="direct cli run",
        resume=None,
        run_name="nightly",
        run_id=None,
        max_iterations=1,
        max_tokens=1000,
        max_hours=1.0,
        worktree=False,
        push=False,
        allow_unsandboxed=True,
    )
    assert cli.cmd_overnight(args) == 0
    assert seen_stop_at_run == [False], "direct CLI start without --run-id must retire stale STOP"


def test_new_m_overlapping_start_and_failed_second_launch_preserve_pending_force_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_workspace(tmp_path)
    monkeypatch.setattr(ov_api, "_require_workspace", lambda wid: paths)
    monkeypatch.setattr(ov_api.sandbox, "in_container", lambda **kw: False)

    calls = {"n": 0}

    def flaky_launch(runner: Any, cfg: Any, root: str, *, argv: List[str], log_path: str) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(pid=1111)
        raise sandbox_launcher.SandboxLauncherError("docker refused second launch")

    monkeypatch.setattr(ov_api.sandbox_launcher, "launch_background", flaky_launch)

    # First run starts and is still active (no end-state yet).
    req1 = ov_api.OvernightStartRequest(objective="run 1", run_name="nightly")
    res1 = asyncio.run(ov_api.start_overnight("ws-r6", req1))
    assert res1["ok"] is True

    # User requests a force stop; watcher has not polled it yet.
    asyncio.run(ov_api.stop_overnight("ws-r6", ov_api.OvernightStopRequest(run_name="nightly", force=True)))
    stop_file = paths.state / RUNS_DIRNAME / "nightly" / "STOP"
    assert stop_file.read_text(encoding="utf-8") == "force\n"

    # Second same-name start arrives while first is active: must be refused and MUST NOT erase STOP.
    req2 = ov_api.OvernightStartRequest(objective="run 2", run_name="nightly")
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(ov_api.start_overnight("ws-r6", req2))
    assert exc_info.value.status_code in (400, 409)
    assert stop_file.is_file(), "pending force STOP was erased by overlapping/refused second start"
    assert stop_file.read_text(encoding="utf-8") == "force\n"


def test_new_m_failed_docker_launch_without_active_file_preserves_existing_force_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _make_workspace(tmp_path, "ws-r6-fail")
    run_dir = paths.state / RUNS_DIRNAME / "nightly"
    run_dir.mkdir(parents=True, exist_ok=True)
    stop_file = run_dir / "STOP"
    stop_file.write_text("force\n", encoding="utf-8")

    monkeypatch.setattr(ov_api, "_require_workspace", lambda wid: paths)
    monkeypatch.setattr(ov_api.sandbox, "in_container", lambda **kw: False)

    def fail_launch(*args: Any, **kwargs: Any) -> Any:
        raise sandbox_launcher.SandboxLauncherError("docker unavailable")

    monkeypatch.setattr(ov_api.sandbox_launcher, "launch_background", fail_launch)

    req = ov_api.OvernightStartRequest(objective="run 2", run_name="nightly")
    with pytest.raises(HTTPException):
        asyncio.run(ov_api.start_overnight("ws-r6-fail", req))
    assert stop_file.is_file(), "refused launch must not erase pre-existing force STOP"
    assert stop_file.read_text(encoding="utf-8") == "force\n"
