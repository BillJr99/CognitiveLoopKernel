"""Red-first tests for the overnight surface fix round: background launch, in-container REST start, and rejected flags."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from clk_harness.config import Paths


def _make_workspace(root: Path, ws_id: str = "ws-fix") -> Paths:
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


def test_rest_in_container_starts_the_run(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from clk_harness import api
    from clk_harness.webui_api import overnight as overnight_api

    paths = _make_workspace(tmp_path, "ws-rest")
    monkeypatch.setattr(overnight_api, "_require_workspace", lambda wid: paths)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.in_container", lambda **kw: True)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.require_container", lambda **kw: None)

    calls: Dict[str, Any] = {"runner": 0, "evaluator": 0}

    def fake_runner(p: Paths) -> str:
        calls["runner"] += 1
        return "runner"

    def fake_evaluator(p: Paths) -> str:
        calls["evaluator"] += 1
        return "evaluator"

    class FakeRun:
        def __init__(self, p, cfg, runner=None, evaluator=None) -> None:
            self.runner = runner
            self.evaluator = evaluator

        def run(self):
            class R:
                status = "complete"
                reason = "done"
                branch = "overnight/nightly"
                iterations = 1
                tokens = 10
                elapsed_s = 1.0
                last_sha = "abc"
            return R()

    monkeypatch.setattr(overnight_api, "_make_runner", fake_runner)
    monkeypatch.setattr(overnight_api, "_make_evaluator", fake_evaluator)
    monkeypatch.setattr(overnight_api, "OvernightRun", FakeRun)
    client = TestClient(api.app)
    resp = client.post("/api/workspaces/ws-rest/overnight", json={"objective": "build widget"})
    assert resp.status_code == 200
    assert calls == {"runner": 1, "evaluator": 1}
    assert resp.json()["status"] == "started"


def test_cli_rejects_worktree_and_push(tmp_path: Path, monkeypatch) -> None:
    from clk_harness import cli
    from clk_harness.orchestration import sandbox_launcher

    paths = _make_workspace(tmp_path, "ws-cli")
    monkeypatch.chdir(paths.root)
    monkeypatch.delenv("CLK_IN_CONTAINER", raising=False)
    monkeypatch.delenv("CLK_OVERNIGHT_UNSANDBOXED", raising=False)
    monkeypatch.setattr(sandbox_launcher.shutil, "which", lambda _n: "/usr/bin/docker")
    monkeypatch.setattr("clk_harness.orchestration.sandbox.in_container", lambda **kw: False)
    monkeypatch.setattr("clk_harness.orchestration.sandbox.require_container", lambda **kw: None)

    parser = cli.build_parser()
    for flag in ("--worktree", "--push"):
        args = parser.parse_args(["overnight", "build widget", flag])
        assert args.func(args) != 0


def test_cli_and_tui_use_the_background_launcher(tmp_path: Path, monkeypatch) -> None:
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


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
