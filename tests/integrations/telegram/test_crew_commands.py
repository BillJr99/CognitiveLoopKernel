"""Tests for the crew Telegram command formatting (s15).

Pure filesystem; no tmux, pi, gh, docker, network or model calls.
"""

from __future__ import annotations

import json
from pathlib import Path

from clk_harness.config import Paths
from clk_harness.integrations.telegram.formatters import format_bearings
from clk_harness.orchestration.crew.digest import bearings, set_mode
from clk_harness.orchestration.crew.state import append_status, create_task, task_dir


def test_telegram_bearings_formats_four_sections(tmp_path: Path) -> None:
    paths = Paths(root=tmp_path)
    paths.ensure()
    create_task(paths, "t1", title="demo")
    append_status(paths, "t1", "BLOCKED", "needs a call")

    text = format_bearings(bearings(paths))

    assert "Fleet" in text
    assert "Needs you" in text
    assert "Recently done" in text
    assert "Next" in text
    assert "t1" in text


def test_push_targets_use_each_chat_workspace(tmp_path: Path, monkeypatch) -> None:
    from clk_harness.integrations.telegram import bot as bot_mod

    base = tmp_path / "workspaces"
    ws1 = base / "ws1"
    ws2 = base / "ws2"
    ws1.mkdir(parents=True)
    ws2.mkdir(parents=True)
    monkeypatch.setenv("CLK_WORKSPACES_DIR", str(base))
    state = bot_mod.BotState(None, {1, 2}, workspace=None, activity_log=None, token="t")
    state.subscribers = {1, 2}
    state.chat_workspace = {1: "ws1", 2: "ws2"}

    targets = bot_mod._wake_targets(state)

    assert targets[1] == ws1
    assert targets[2] == ws2


def test_quiet_suppresses_routine_wakes(tmp_path: Path) -> None:
    from clk_harness.integrations.telegram import bot as bot_mod

    paths = Paths(root=tmp_path)
    paths.ensure()
    assert bot_mod._chat_should_push(paths) is False
    set_mode(paths, afk=True, quiet=True)
    assert bot_mod._chat_should_push(paths) is False
    set_mode(paths, afk=True, quiet=False)
    assert bot_mod._chat_should_push(paths) is True
    set_mode(paths, afk=False, quiet=False)
    assert bot_mod._chat_should_push(paths) is False


def test_crew_pr_reads_task_meta(tmp_path: Path) -> None:
    from clk_harness.integrations.telegram import bot as bot_mod

    paths = Paths(root=tmp_path)
    paths.ensure()
    create_task(paths, "t1", title="demo")
    (task_dir(paths, "t1") / "meta.json").write_text(
        json.dumps({"pr_url": "https://example.invalid/pr/1"}), encoding="utf-8"
    )
    assert bot_mod._crew_pr(paths, "t1") == "https://example.invalid/pr/1"
    assert bot_mod._crew_pr(paths, "missing") == ""
