"""Session teardown and slash-command behavior."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from clk_harness.config import Paths


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


def test_teardown_closes_only_recorded_workers(paths: Paths, tmp_path: Path) -> None:
    from clk_harness.team.mux_headless import HeadlessMux
    from clk_harness.team.session import SessionManager

    mux = HeadlessMux(log_dir=tmp_path / "logs")
    session = SessionManager(paths, mux=mux)
    session.open_worker("w1", ["cat"], cwd=tmp_path, provider="local")
    assert {h.name for h in session.handles()} == {"w1"}

    closed = session.close_all()
    assert closed == ["w1"]
    assert session.handles() == []
    rows = json.loads((paths.clk / "team.json").read_text(encoding="utf-8"))["workers"] if (
        paths.clk / "team.json"
    ).exists() else []
    assert rows == []


def test_two_sessions_close_their_own(paths: Paths, tmp_path: Path) -> None:
    from clk_harness.team.mux_headless import HeadlessMux
    from clk_harness.team.session import SessionManager

    a = SessionManager(paths, mux=HeadlessMux(log_dir=tmp_path / "a"))
    b = SessionManager(paths, mux=HeadlessMux(log_dir=tmp_path / "b"))
    a.open_worker("mine", ["cat"], cwd=tmp_path)
    b.open_worker("theirs", ["cat"], cwd=tmp_path)

    assert a.close_all() == ["mine"]
    assert {h.name for h in b.handles()} == {"theirs"}
    assert b.close_all() == ["theirs"]


def test_prompt_slash_commands(paths: Paths, capsys) -> None:
    """`/prompts`, `/prompt add`, `/prompt drop` drive the orchestrator."""
    from clk_harness.orchestrator import Orchestrator

    orch = Orchestrator(paths)
    first = orch.add_prompt("first task")
    orch.add_prompt("second task")

    prompts = [p["id"] for p in orch.prompts()]
    assert len(prompts) == 2 and first["id"] in prompts
    remaining = orch.drop_prompt(first["id"])
    assert first["id"] not in [p["id"] for p in remaining]

    priority = orch.set_priority(remaining[0]["id"], 3)
    assert priority["priority"] == 3


def test_prompt_order_lists_run_order(paths: Paths) -> None:
    from clk_harness.orchestrator import Orchestrator

    orch = Orchestrator(paths)
    orch.add_prompt("alpha", files=["src/a.py"])
    order = orch.schedule()
    assert [g["id"] for g in order] == ["alpha"]
