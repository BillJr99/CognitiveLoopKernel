"""Tests for the overnight surfaces: CLI, TUI, Telegram, and REST API.

All tests run without tmux, pi, gh, docker, network, or model calls.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from clk_harness.config import Paths
from clk_harness.orchestration.overnight import END_STATE_FILE, RUNS_DIRNAME


def _make_workspace(root: Path, ws_id: str = "ws-ov") -> Paths:
    ws = root / ws_id
    paths = Paths(root=ws)
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.state.mkdir(parents=True, exist_ok=True)
    paths.logs.mkdir(parents=True, exist_ok=True)
    (paths.config / "clk.config.json").write_text(
        json.dumps({"overnight": {"container": {"image": "clk:test", "env_names": ["OPENAI_API_KEY"]}}}),
        encoding="utf-8",
    )
    (paths.config / "providers.json").write_text(json.dumps({"active": "shell"}), encoding="utf-8")
    (paths.config / "agents.json").write_text(json.dumps({"agents": {}}), encoding="utf-8")
    return paths


def test_cli_overnight_parses_flags_and_calls_launcher(tmp_path: Path, monkeypatch) -> None:
    from clk_harness import cli
    from clk_harness.orchestration import sandbox_launcher

    paths = _make_workspace(tmp_path, "proj")
    monkeypatch.chdir(paths.root)
    monkeypatch.delenv("CLK_IN_CONTAINER", raising=False)
    monkeypatch.delenv("CLK_OVERNIGHT_UNSANDBOXED", raising=False)

    launched: List[Dict[str, Any]] = []

    def fake_launch(runner, cfg, worktree, env_names=None, argv=(), *, log_path=None):  # noqa: ANN001
        launched.append({
            "cfg": cfg,
            "worktree": worktree,
            "env_names": env_names,
            "argv": list(argv),
            "log_path": log_path,
        })
        return 0

    monkeypatch.setattr(sandbox_launcher, "launch_background", fake_launch)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.in_container", lambda **kw: False)

    parser = cli.build_parser()
    args = parser.parse_args([
        "overnight", "ship overnight feature",
        "--max-iterations", "7",
        "--max-tokens", "50000",
        "--max-hours", "2.5",
        "--resume", "overnight/prev",
    ])
    assert args.objective == "ship overnight feature"
    assert args.max_iterations == 7
    assert args.max_tokens == 50000
    assert args.max_hours == 2.5
    assert args.resume == "overnight/prev"
    assert args.allow_unsandboxed is False

    rc = args.func(args)
    assert rc == 0
    assert len(launched) == 1
    assert launched[0]["worktree"] == str(paths.root)
    argv = launched[0]["argv"]
    assert argv[:3] == ["clk", "overnight", "ship overnight feature"]
    assert "--max-iterations" in argv and "7" in argv
    assert "--max-tokens" in argv and "50000" in argv
    assert "--max-hours" in argv and "2.5" in argv
    assert "--worktree" not in argv
    assert "--push" not in argv
    assert "--resume" in argv and "overnight/prev" in argv


def test_cli_refuses_outside_container_without_flag(tmp_path: Path, monkeypatch, capsys) -> None:
    from clk_harness import cli
    from clk_harness.orchestration import sandbox_launcher

    paths = _make_workspace(tmp_path, "proj-refuse")
    monkeypatch.chdir(paths.root)
    monkeypatch.delenv("CLK_IN_CONTAINER", raising=False)
    monkeypatch.delenv("CLK_OVERNIGHT_UNSANDBOXED", raising=False)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.in_container", lambda **kw: False)
    monkeypatch.setattr(sandbox_launcher.shutil, "which", lambda _name: None)

    parser = cli.build_parser()
    args = parser.parse_args(["overnight", "do something"])
    rc = args.func(args)
    captured = capsys.readouterr()
    assert rc != 0
    combined = (captured.out + captured.err).lower()
    assert "docker" in combined or "container" in combined or "unsandboxed" in combined


def test_rest_overnight_status_reads_end_state(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from clk_harness import api
    from clk_harness.webui_api import overnight as overnight_api

    paths = _make_workspace(tmp_path, "ws-status")
    run_dir = paths.state / RUNS_DIRNAME / "nightly"
    run_dir.mkdir(parents=True, exist_ok=True)
    end_state = {
        "status": "complete",
        "reason": "done",
        "branch": "overnight/nightly",
        "iterations": 4,
        "tokens": 12345,
        "elapsed_s": 61.2,
        "last_sha": "abc1234",
    }
    (run_dir / END_STATE_FILE).write_text(json.dumps(end_state), encoding="utf-8")

    monkeypatch.setattr(overnight_api, "_require_workspace", lambda wid: paths)
    client = TestClient(api.app)
    resp = client.get("/api/workspaces/ws-status/overnight")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["status"] == "complete"
    assert body["end_state"]["branch"] == "overnight/nightly"
    assert body["end_state"]["iterations"] == 4


def test_rest_stop_writes_stop_file(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from clk_harness import api
    from clk_harness.webui_api import overnight as overnight_api

    paths = _make_workspace(tmp_path, "ws-stop")
    monkeypatch.setattr(overnight_api, "_require_workspace", lambda wid: paths)
    client = TestClient(api.app)
    resp = client.post("/api/workspaces/ws-stop/overnight/stop", json={"run_name": "nightly"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    stop_file = paths.state / RUNS_DIRNAME / "nightly" / "STOP"
    assert stop_file.is_file()
    events_file = paths.logs / "activity.jsonl"
    assert events_file.is_file()
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(e.get("event") == "overnight_stop_requested" for e in events)


def test_rest_overnight_start_calls_launcher_and_logs_event(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from clk_harness import api
    from clk_harness.orchestration import sandbox_launcher
    from clk_harness.webui_api import overnight as overnight_api

    paths = _make_workspace(tmp_path, "ws-start")
    monkeypatch.setattr(overnight_api, "_require_workspace", lambda wid: paths)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.in_container", lambda **kw: False)

    calls: List[List[str]] = []

    def fake_launch(runner, cfg, worktree, env_names=None, argv=(), *, log_path=None):  # noqa: ANN001
        calls.append(list(argv))
        return 0

    monkeypatch.setattr(sandbox_launcher, "launch_background", fake_launch)
    client = TestClient(api.app)
    resp = client.post(
        "/api/workspaces/ws-start/overnight",
        json={"objective": "build widget", "max_iterations": 5},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert len(calls) == 1
    assert calls[0][:3] == ["clk", "overnight", "build widget"]
    events_file = paths.logs / "activity.jsonl"
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(e.get("event") == "overnight_started" for e in events)


def test_tui_overnight_help_row() -> None:
    from clk_harness.tui.app import TuiApp

    cmds = [row[0] for row in TuiApp._HELP_ROWS]
    assert any(cmd.startswith("/overnight") for cmd in cmds)


def test_tui_overnight_stop_and_status(tmp_path: Path) -> None:
    from clk_harness.tui.commands import Job, Worker
    from clk_harness.tui.dashboard import DashboardState

    paths = _make_workspace(tmp_path, "tui-ov")
    state = DashboardState([], paths=paths)
    worker = Worker(paths, None, None, state, {}, {})  # type: ignore[arg-type]
    worker._dispatch(Job("overnight", {"action": "stop", "run_name": "nightly"}))
    assert (paths.state / RUNS_DIRNAME / "nightly" / "STOP").is_file()
    worker._dispatch(Job("overnight", {"action": "status", "run_name": "nightly"}))
    assert any("overnight" in entry.text.lower() for entry in state.log)


def test_telegram_overnight_formatter() -> None:
    from clk_harness.integrations.telegram import formatters

    summary = formatters.format_overnight_summary(
        {
            "status": "complete",
            "reason": "all tasks done",
            "branch": "overnight/nightly",
            "iterations": 3,
            "tokens": 4200,
            "elapsed_s": 120.0,
            "last_sha": "deadbee",
        },
        run_name="nightly",
    )
    assert "complete" in summary
    assert "overnight/nightly" in summary
    assert "deadbee" in summary


def test_telegram_overnight_commands() -> None:
    pytest.importorskip("httpx")
    from clk_harness.integrations.telegram import bot

    assert "/overnight" in bot.HELP_TEXT

    replies: List[str] = []

    class FakeHttp:
        async def post(self, url: str, json: Dict[str, Any] | None = None):  # noqa: ANN001, A002
            if url.endswith("/overnight/stop"):
                return SimpleNamespace(
                    raise_for_status=lambda: None,
                    json=lambda: {"ok": True, "run_name": (json or {}).get("run_name", "nightly")},
                )
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    "ok": True,
                    "run_name": "nightly",
                    "status": "started",
                    "run_id": "r1",
                    "end_state": None,
                },
            )

    class FakeClient:
        def _c(self):  # noqa: ANN202
            return FakeHttp()

    state = bot.BotState(
        client=FakeClient(),  # type: ignore[arg-type]
        allowlist={1},
        workspace="ws-1",
        activity_log=None,
        token="123456:fake_token_value_for_testing_only_12345",
    )

    class FakeChat:
        id = 1

        async def send_message(self, text: str) -> None:
            replies.append(text)

    update = SimpleNamespace(
        effective_chat=FakeChat(),
        effective_user=SimpleNamespace(id=1),
    )
    ctx_start = SimpleNamespace(application=SimpleNamespace(bot_data={"state": state}), args=["fix", "bugs"])
    ctx_stop = SimpleNamespace(application=SimpleNamespace(bot_data={"state": state}), args=["stop"])

    asyncio.run(bot.cmd_overnight(update, ctx_start))
    asyncio.run(bot.cmd_overnight(update, ctx_stop))
    assert any("started" in r.lower() for r in replies)
    assert any("stop" in r.lower() for r in replies)


def test_rest_in_container_starts_the_run(tmp_path: Path, monkeypatch) -> None:
    """Red-first: the in-container REST branch must actually start the loop."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from clk_harness import api
    from clk_harness.webui_api import overnight as overnight_api

    paths = _make_workspace(tmp_path, "ws-rest")
    monkeypatch.setattr(overnight_api, "_require_workspace", lambda wid: paths)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.in_container", lambda **kw: True)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.require_container", lambda **kw: None)

    started: List[str] = []
    monkeypatch.setattr(
        overnight_api, "_start_in_container_async",
        lambda paths, cfg, run_name, req, run_id="": started.append(run_name),
    )
    client = TestClient(api.app)
    resp = client.post("/api/workspaces/ws-rest/overnight", json={"objective": "build widget"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "started"
    assert started == ["nightly"]


def test_rest_in_container_registers_crew_task_and_honors_cap(tmp_path: Path, monkeypatch) -> None:
    """The in-container REST branch is a crew task and honors crew.max_parallel."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from clk_harness import api
    from clk_harness.orchestration.crew.state import task_dir
    from clk_harness.webui_api import overnight as overnight_api

    paths = _make_workspace(tmp_path, "ws-rest-crew")
    (paths.config / "clk.config.json").write_text(
        json.dumps({"crew": {"max_parallel": 1}}), encoding="utf-8"
    )
    monkeypatch.setattr(overnight_api, "_require_workspace", lambda wid: paths)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.in_container", lambda **kw: True)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.require_container", lambda **kw: None)

    started: List[str] = []
    monkeypatch.setattr(
        overnight_api, "_start_in_container_async",
        lambda paths, cfg, run_name, req, run_id="": started.append(run_name),
    )
    client = TestClient(api.app)
    first = client.post(
        "/api/workspaces/ws-rest-crew/overnight",
        json={"objective": "build widget", "run_name": "first"},
    )
    assert first.status_code == 200, first.text
    assert started == ["first"]
    assert task_dir(paths, "overnight-first").is_dir()

    second = client.post(
        "/api/workspaces/ws-rest-crew/overnight",
        json={"objective": "other work", "run_name": "second"},
    )
    assert second.status_code == 409, second.text
    assert started == ["first"]
    assert not task_dir(paths, "overnight-second").exists()


def _init_repo(paths: Paths) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=paths.root, check=True)
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "user.name=Test", "-c", "user.email=test",
         "commit", "--allow-empty", "-m", "initial"],
        cwd=paths.root, check=True,
    )


def test_cli_launches_worktree_but_rejects_push(tmp_path: Path, monkeypatch, capsys) -> None:
    from clk_harness import cli
    from clk_harness.orchestration import sandbox_launcher
    from clk_harness.orchestration.crew.state import load_task
    from clk_harness.orchestration.crew.worktrees import wt_dir

    paths = _make_workspace(tmp_path, "ws-cli")
    monkeypatch.chdir(paths.root)
    monkeypatch.delenv("CLK_IN_CONTAINER", raising=False)
    monkeypatch.delenv("CLK_OVERNIGHT_UNSANDBOXED", raising=False)
    monkeypatch.setattr(sandbox_launcher.shutil, "which", lambda _n: "/usr/bin/docker")
    monkeypatch.setattr("clk_harness.orchestration.sandbox.in_container", lambda **kw: False)
    launched: List[List[str]] = []
    monkeypatch.setattr(
        sandbox_launcher, "launch_background",
        lambda *a, **k: launched.append(k["argv"]) or type("H", (), {"pid": 1})(),
    )

    parser = cli.build_parser()
    # --push still refused
    args = parser.parse_args(["overnight", "build widget", "--push"])
    rc = args.func(args)
    captured = capsys.readouterr()
    assert rc == 2
    assert "not supported" in (captured.out + captured.err).lower()
    assert launched == []

    args = parser.parse_args(["overnight", "build widget", "--worktree"])
    assert args.func(args) == 0
    assert len(launched) == 1 and "--worktree" in launched[0] and "--run-id" in launched[0]
    task = load_task(paths, "overnight-nightly")
    assert task and task.worktree == str(wt_dir(paths, task.id))


@pytest.mark.skipif(shutil.which("git") is None, reason="git needed")
@pytest.mark.parametrize("isolated", [False, True])
def test_cli_admits_direct_container_start(tmp_path: Path, monkeypatch, capsys, isolated) -> None:
    from clk_harness import cli
    from clk_harness.orchestration import sandbox_launcher
    from clk_harness.orchestration.crew.state import crew_dir, load_task
    from clk_harness.orchestration.crew.worktrees import reserve_slot, wt_dir

    paths = _make_workspace(tmp_path, "ws-cli-in")
    monkeypatch.chdir(paths.root)
    monkeypatch.delenv("CLK_OVERNIGHT_UNSANDBOXED", raising=False)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.in_container", lambda **kw: True)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.require_container", lambda **kw: None)
    monkeypatch.setattr(cli, "_ensure_initialized", lambda paths: True)
    monkeypatch.setattr(cli, "load_clk_config", lambda paths: {})
    monkeypatch.setattr(cli, "_capture_idea", lambda paths, objective: None)
    monkeypatch.setattr(cli, "_make_runner", lambda paths: None)
    monkeypatch.setattr(cli, "_make_evaluator", lambda paths: None)
    monkeypatch.setattr(cli, "init_log_file", lambda *a, **k: None)
    monkeypatch.setattr(cli, "close_log", lambda: None)

    _init_repo(paths)
    slot = crew_dir(paths) / "slots" / "overnight-nightly"
    run_calls: List[Path] = []

    class FakeRun:
        def __init__(self, *a, **k) -> None:
            assert slot.exists()
            run_calls.append(a[0].root)

        def run(self):
            result = type(
                "R",
                (),
                {
                    "status": "complete",
                    "reason": "ok",
                    "branch": "overnight/nightly",
                    "iterations": 1,
                    "tokens": 0,
                },
            )
            return result()

        def summary(self):
            return "ok"

    monkeypatch.setattr("clk_harness.orchestration.overnight.OvernightRun", FakeRun)
    launched: List[int] = []
    monkeypatch.setattr(
        sandbox_launcher, "launch_background",
        lambda *a, **k: launched.append(1) or 0,
    )

    parser = cli.build_parser()
    args = parser.parse_args(["overnight", "build widget"] + (["--worktree"] if isolated else []))
    assert args.func(args) == 0
    assert launched == []
    task = load_task(paths, "overnight-nightly")
    assert task and task.branch == "overnight/nightly" and task.shape == "overnight"
    wt = wt_dir(paths, task.id)
    assert run_calls == [wt if isolated else paths.root]
    assert task.worktree == (str(wt) if isolated else "")
    if isolated:
        assert (wt / ".git").is_file()
        for root, branch in [(wt, task.branch), (paths.root, "main")]:
            assert subprocess.check_output(["git", "branch", "--show-current"], cwd=root, text=True).strip() == branch
    assert not slot.exists()
    if not isolated:
        retry = parser.parse_args(["overnight", "--resume", "custom", "--worktree"])
        assert retry.func(retry) == 0
        updated = load_task(paths, task.id)
        assert updated and updated.worktree == str(wt) and updated.branch == "custom"
        assert run_calls.pop() == wt
    for other in ("a", "b", "c"):
        assert reserve_slot(paths, other, max_parallel=3)
    assert args.func(args) == 2
    assert "cap full" in capsys.readouterr().err
    assert len(run_calls) == 1


@pytest.mark.skipif(shutil.which("git") is None, reason="git needed")
def test_web_runs_in_worktree(tmp_path: Path, monkeypatch) -> None:
    from clk_harness.orchestration.crew.worktrees import wt_dir

    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from clk_harness import api
    from clk_harness.webui_api import overnight as overnight_api

    paths = _make_workspace(tmp_path, "ws-rest-wt")
    monkeypatch.setattr(overnight_api, "_require_workspace", lambda wid: paths)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.in_container", lambda **kw: True)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.require_container", lambda **kw: None)
    _init_repo(paths)
    started: List[Path] = []
    monkeypatch.setattr(
        overnight_api, "_start_in_container_async",
        lambda paths, cfg, run_name, req, run_id="": started.append(paths.root),
    )
    client = TestClient(api.app)
    resp = client.post(
        "/api/workspaces/ws-rest-wt/overnight", json={"objective": "build widget", "worktree": True}
    )
    assert resp.status_code == 200
    assert started == [wt_dir(paths, "overnight-nightly")]
    assert (started[0] / ".git").is_file()


def test_cli_and_tui_use_the_background_launcher(tmp_path: Path, monkeypatch) -> None:
    """Red-first: CLI and TUI must launch in the background, not block."""
    from clk_harness import cli
    from clk_harness.orchestration import sandbox_launcher
    from clk_harness.tui.commands import Worker
    from clk_harness.tui.dashboard import DashboardState

    paths = _make_workspace(tmp_path, "ws-bg")
    monkeypatch.chdir(paths.root)
    monkeypatch.delenv("CLK_IN_CONTAINER", raising=False)
    monkeypatch.delenv("CLK_OVERNIGHT_UNSANDBOXED", raising=False)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.in_container", lambda **kw: False)
    monkeypatch.setattr(sandbox_launcher.shutil, "which", lambda _n: "/usr/bin/docker")

    calls: List[str] = []

    def fake_bg(runner, cfg, worktree, env_names=None, argv=(), *, log_path=None):
        calls.append("bg")
        return 0

    def fake_fg(runner, cfg, worktree, env_names=None, argv=()):
        calls.append("fg")
        return 0

    monkeypatch.setattr(sandbox_launcher, "launch_background", fake_bg)
    monkeypatch.setattr(sandbox_launcher, "launch", fake_fg)

    parser = cli.build_parser()
    args = parser.parse_args(["overnight", "build widget"])
    assert args.func(args) == 0

    state = DashboardState([], paths=paths)
    worker = Worker(paths, None, None, state, {}, {})  # type: ignore[arg-type]
    worker._do_overnight({"objective": "build widget"})
    assert calls == ["bg"]


def test_rest_allow_unsandboxed_outside_container_starts_the_run(tmp_path: Path, monkeypatch) -> None:
    """Red-first: allow_unsandboxed outside the container must start the loop, not no-op."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from clk_harness import api
    from clk_harness.webui_api import overnight as overnight_api

    paths = _make_workspace(tmp_path, "ws-unsandboxed")
    monkeypatch.setattr(overnight_api, "_require_workspace", lambda wid: paths)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.in_container", lambda **kw: False)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.require_container", lambda **kw: None)
    started: List[str] = []
    monkeypatch.setattr(
        overnight_api, "_start_in_container_async",
        lambda paths, cfg, run_name, req, run_id="": started.append(run_name),
    )
    client = TestClient(api.app)
    resp = client.post(
        "/api/workspaces/ws-unsandboxed/overnight",
        json={"objective": "build widget", "allow_unsandboxed": True},
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert started == ["nightly"]


def test_interrupt_handler_reads_force_from_stop_file(tmp_path: Path) -> None:
    """Red-first: a STOP file holding 'force' must poll as force, not graceful."""
    from clk_harness.orchestration.overnight_wait import InterruptHandler

    stop = tmp_path / "STOP"
    stop.write_text("force\n", encoding="utf-8")
    assert InterruptHandler(stop_file=stop).poll() == "force"
    stop.write_text("stop\n", encoding="utf-8")
    assert InterruptHandler(stop_file=stop).poll() == "graceful"


def test_rest_force_stop_writes_force_marker(tmp_path: Path, monkeypatch) -> None:
    """Red-first: force=True must write a marker the interrupt handler reads as force."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from clk_harness import api
    from clk_harness.webui_api import overnight as overnight_api

    paths = _make_workspace(tmp_path, "ws-force")
    monkeypatch.setattr(overnight_api, "_require_workspace", lambda wid: paths)
    client = TestClient(api.app)
    resp = client.post(
        "/api/workspaces/ws-force/overnight/stop",
        json={"run_name": "nightly", "force": True},
    )
    assert resp.status_code == 200
    stop = paths.state / RUNS_DIRNAME / "nightly" / "STOP"
    assert stop.read_text(encoding="utf-8").strip() == "force"


def test_cli_rejects_invalid_run_name(tmp_path: Path, monkeypatch, capsys) -> None:
    """Red-first: a run name with '..' must be rejected before any launch."""
    from clk_harness import cli
    from clk_harness.orchestration import sandbox_launcher

    paths = _make_workspace(tmp_path, "ws-badname")
    monkeypatch.chdir(paths.root)
    monkeypatch.delenv("CLK_IN_CONTAINER", raising=False)
    monkeypatch.delenv("CLK_OVERNIGHT_UNSANDBOXED", raising=False)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.in_container", lambda **kw: False)
    launched: List[int] = []
    monkeypatch.setattr(
        sandbox_launcher, "launch_background",
        lambda *a, **k: launched.append(1) or 0,
    )

    parser = cli.build_parser()
    args = parser.parse_args(["overnight", "build widget", "--run-name", "../../escape"])
    rc = args.func(args)
    captured = capsys.readouterr()
    assert rc == 2, (rc, captured.out + captured.err)
    assert "invalid overnight run_name" in (captured.out + captured.err)
    assert launched == []


def test_tui_rejects_invalid_run_name(tmp_path: Path) -> None:
    """Red-first: an invalid run name must not escape the state directory."""
    from clk_harness.tui.commands import Job, Worker
    from clk_harness.tui.dashboard import DashboardState

    paths = _make_workspace(tmp_path, "tui-badname")
    state = DashboardState([], paths=paths)
    worker = Worker(paths, None, None, state, {}, {})  # type: ignore[arg-type]
    worker._dispatch(Job("overnight", {"action": "stop", "run_name": "../../escape"}))
    assert not (paths.root / ".clk" / "escape").exists()
    assert any("invalid overnight run_name" in entry.text for entry in state.log)


def test_docker_runner_background_reports_missing_log_dir(tmp_path: Path, monkeypatch) -> None:
    """Red-first: a missing log directory must raise SandboxLauncherError, not AttributeError."""
    from clk_harness.orchestration import sandbox_launcher

    monkeypatch.setattr(sandbox_launcher.shutil, "which", lambda _n: "/usr/bin/docker")
    bad = tmp_path / "missing" / "overnight.log"
    with pytest.raises(sandbox_launcher.SandboxLauncherError):
        sandbox_launcher.docker_runner_background(["docker", "version"], log_path=str(bad))


def test_telegram_overnight_completion_notification() -> None:
    """Red-first: the initiating chat gets the end-of-run summary."""
    pytest.importorskip("httpx")
    from clk_harness.integrations.telegram import bot

    replies: List[str] = []
    end_state = {
        "status": "complete",
        "reason": "done",
        "branch": "overnight/nightly",
        "iterations": 2,
        "tokens": 1000,
        "elapsed_s": 10.0,
        "last_sha": "1234567",
        "run_id": "r1",
    }

    class FakeHttp:
        async def get(self, url: str, params: Dict[str, Any] | None = None):  # noqa: ANN001, ANN202
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"ok": True, "run_name": "nightly", "end_state": end_state},
            )

    class FakeClient:
        def _c(self):  # noqa: ANN202
            return FakeHttp()

    state = bot.BotState(
        client=FakeClient(),  # type: ignore[arg-type]
        allowlist={1},
        workspace="ws-1",
        activity_log=None,
        token="123456:fake_token_value_for_testing_only_12345",
    )

    class FakeChat:
        id = 1

        async def send_message(self, text: str) -> None:
            replies.append(text)

    asyncio.run(
        bot._watch_overnight_completion(state, FakeChat(), "ws-1", "nightly", "r1", poll_interval=0.01)
    )
    assert any("overnight/nightly" in r for r in replies)


def test_telegram_overnight_start_watches_completion(monkeypatch) -> None:
    """Red-first: /overnight wires the completion watcher for the initiating chat."""
    pytest.importorskip("httpx")
    from clk_harness.integrations.telegram import bot

    calls: List[tuple] = []

    def fake_watch(state, chat, workspace, run_name, run_id, **kwargs):  # noqa: ANN001, ANN202, ANN003
        calls.append((workspace, run_name, run_id))

        async def _noop() -> None:
            return None

        return _noop()

    monkeypatch.setattr(bot, "_watch_overnight_completion", fake_watch)

    class FakeHttp:
        async def post(self, url: str, json: Dict[str, Any] | None = None):  # noqa: ANN001, ANN202
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"ok": True, "run_name": "nightly", "status": "started", "run_id": "r1"},
            )

    class FakeClient:
        def _c(self):  # noqa: ANN202
            return FakeHttp()

    state = bot.BotState(
        client=FakeClient(),  # type: ignore[arg-type]
        allowlist={1},
        workspace="ws-1",
        activity_log=None,
        token="123456:fake_token_value_for_testing_only_12345",
    )

    class FakeChat:
        id = 1

        async def send_message(self, text: str) -> None:
            return None

    update = SimpleNamespace(effective_chat=FakeChat(), effective_user=SimpleNamespace(id=1))
    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"state": state}), args=["fix", "bugs"])
    asyncio.run(bot.cmd_overnight(update, ctx))
    assert calls == [("ws-1", "nightly", "r1")]


def test_rest_in_container_start_captures_the_objective(tmp_path: Path, monkeypatch) -> None:
    """Red-first: the in-container REST start must save the objective as the workspace idea."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from clk_harness import api
    from clk_harness.webui_api import overnight as overnight_api

    paths = _make_workspace(tmp_path, "ws-idea")
    (paths.state / "idea.json").write_text(
        json.dumps({"title": "Old", "statement": "old task"}), encoding="utf-8"
    )
    monkeypatch.setattr(overnight_api, "_require_workspace", lambda wid: paths)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.in_container", lambda **kw: True)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.require_container", lambda **kw: None)
    monkeypatch.setattr("clk_harness.cli._make_runner", lambda paths: None)
    monkeypatch.setattr("clk_harness.cli._make_evaluator", lambda paths: None)

    class FakeRun:
        def __init__(self, paths, cfg, *, runner, evaluator) -> None:  # noqa: ANN001, ANN002
            self.cfg = cfg

        def run(self) -> None:
            return None

    monkeypatch.setattr("clk_harness.orchestration.overnight.OvernightRun", FakeRun)
    client = TestClient(api.app)
    resp = client.post("/api/workspaces/ws-idea/overnight", json={"objective": "new task"})
    assert resp.status_code == 200
    idea = json.loads((paths.state / "idea.json").read_text(encoding="utf-8"))
    assert idea["statement"] == "new task"


def test_docker_runner_background_log_open_failure_is_clear(tmp_path: Path, monkeypatch) -> None:
    """Red-first: a missing log directory must report the log path, not a missing docker."""
    from clk_harness.orchestration import sandbox_launcher

    monkeypatch.setattr(sandbox_launcher.shutil, "which", lambda _n: "/usr/bin/docker")
    bad = tmp_path / "missing" / "overnight.log"
    with pytest.raises(sandbox_launcher.SandboxLauncherError) as exc:
        sandbox_launcher.docker_runner_background(["docker", "version"], log_path=str(bad))
    assert "overnight.log" in str(exc.value)
    assert "docker was not found" not in str(exc.value)


def test_telegram_consecutive_nightly_runs_notify_only_the_new_run() -> None:
    """Red-first: the watcher must ignore the previous run's end state and report the new one."""
    pytest.importorskip("httpx")
    from clk_harness.integrations.telegram import bot

    replies: List[str] = []
    end_states = [
        {"status": "complete", "run_id": "old", "reason": "old run", "branch": "overnight/nightly",
         "iterations": 1, "tokens": 1, "elapsed_s": 1.0, "last_sha": "oldsha"},
        {"status": "complete", "run_id": "new", "reason": "new run", "branch": "overnight/nightly",
         "iterations": 2, "tokens": 2, "elapsed_s": 2.0, "last_sha": "newsha"},
    ]

    class FakeHttp:
        async def get(self, url: str, params: Dict[str, Any] | None = None):  # noqa: ANN001, ANN202
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"ok": True, "run_name": "nightly", "end_state": end_states.pop(0)},
            )

    class FakeClient:
        def _c(self):  # noqa: ANN202
            return FakeHttp()

    state = bot.BotState(
        client=FakeClient(),  # type: ignore[arg-type]
        allowlist={1},
        workspace="ws-1",
        activity_log=None,
        token="123456:fake_token_value_for_testing_only_12345",
    )

    class FakeChat:
        id = 1

        async def send_message(self, text: str) -> None:
            replies.append(text)

    asyncio.run(
        bot._watch_overnight_completion(state, FakeChat(), "ws-1", "nightly", "new", poll_interval=0.01)
    )
    assert len(replies) == 1
    assert "newsha" in replies[0]
    assert "oldsha" not in replies[0]


def test_telegram_watcher_bounds_the_wait() -> None:
    """Red-first: the watcher gives up after max_attempts instead of polling forever."""
    pytest.importorskip("httpx")
    from clk_harness.integrations.telegram import bot

    replies: List[str] = []

    class FakeHttp:
        async def get(self, url: str, params: Dict[str, Any] | None = None):  # noqa: ANN001, ANN202
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    "ok": True,
                    "run_name": "nightly",
                    "end_state": {"status": "complete", "run_id": "other", "last_sha": "x"},
                },
            )

    class FakeClient:
        def _c(self):  # noqa: ANN202
            return FakeHttp()

    state = bot.BotState(
        client=FakeClient(),  # type: ignore[arg-type]
        allowlist={1},
        workspace="ws-1",
        activity_log=None,
        token="123456:fake_token_value_for_testing_only_12345",
    )

    class FakeChat:
        id = 1

        async def send_message(self, text: str) -> None:
            replies.append(text)

    asyncio.run(
        bot._watch_overnight_completion(
            state, FakeChat(), "ws-1", "nightly", "new", poll_interval=0.01, max_attempts=3
        )
    )
    assert replies == []
