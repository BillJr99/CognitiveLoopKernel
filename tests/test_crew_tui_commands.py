"""Tests for the crew slash commands in the TUI (s15).

Pure filesystem and fakes; no tmux, pi, gh, docker, network or model calls.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from clk_harness.config import (
    DEFAULT_AGENTS,
    DEFAULT_CLK_CONFIG,
    DEFAULT_PROVIDERS,
    Paths,
    save_json,
)
from clk_harness.orchestration.crew.state import append_status, create_task
from clk_harness.tui import DashboardState, Worker


@pytest.fixture
def worker(tmp_path: Path) -> Worker:
    paths = Paths(root=tmp_path)
    paths.ensure()
    save_json(paths.config / "clk.config.json", DEFAULT_CLK_CONFIG)
    save_json(paths.config / "providers.json", DEFAULT_PROVIDERS)
    save_json(paths.config / "agents.json", DEFAULT_AGENTS)
    state = DashboardState(["chief"], paths=paths, agents_cfg=DEFAULT_AGENTS)
    w = Worker.__new__(Worker)
    w.paths = paths
    w.state = state
    w.clk_cfg = DEFAULT_CLK_CONFIG
    w.providers_cfg = DEFAULT_PROVIDERS
    w.runner = object()
    return w


def _log_text(state: DashboardState) -> str:
    return "\n".join(line.text for line in state.log)


def test_ahoy_command_writes_digest_to_log(worker: Worker) -> None:
    create_task(worker.paths, "t1", title="demo")
    worker._do_ahoy("")
    text = _log_text(worker.state)
    assert "Fleet" in text
    assert "t1" in text
    assert "demo" in text


def test_unknown_arg_help(worker: Worker) -> None:
    worker._do_bearings("bogus")
    assert "usage" in _log_text(worker.state).lower()

    worker._do_quiet("bogus")
    assert "usage" in _log_text(worker.state).lower()

    worker._do_crew("bogus")
    assert "usage" in _log_text(worker.state).lower()


def test_crew_command_lists_tasks(worker: Worker) -> None:
    create_task(worker.paths, "t1", title="demo")
    append_status(worker.paths, "t1", "BLOCKED", "needs a call")
    worker._do_crew("")
    text = _log_text(worker.state)
    assert "t1" in text
    assert "BLOCKED" in text


def test_quiet_and_afk_persist(worker: Worker) -> None:
    from clk_harness.orchestration.crew.digest import get_mode

    worker._do_quiet("")
    worker._do_afk("")
    mode = get_mode(worker.paths)
    assert mode.quiet is True
    assert mode.afk is True

    worker._do_quiet("off")
    mode = get_mode(worker.paths)
    assert mode.quiet is False
    assert mode.afk is True


def test_crew_counts_from_registry(worker: Worker) -> None:
    from clk_harness.tui.commands import _crew_counts

    create_task(worker.paths, "running", title="running")
    blocked = create_task(worker.paths, "blocked", title="blocked")
    append_status(worker.paths, blocked.id, "BLOCKED", "needs help")
    done = create_task(worker.paths, "done", title="done")
    append_status(worker.paths, done.id, "DONE", "finished")
    assert _crew_counts(worker.paths) == (1, 1)


def test_a_folded_dead_marker_is_not_counted_blocked(worker: Worker) -> None:
    from clk_harness.tui.commands import _crew_counts

    ghost = create_task(worker.paths, "ghost", title="gone")
    append_status(worker.paths, ghost.id, "DEAD", "no live backend")
    assert _crew_counts(worker.paths) == (0, 0)
