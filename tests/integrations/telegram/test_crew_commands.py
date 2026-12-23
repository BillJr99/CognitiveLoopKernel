"""Tests for the crew Telegram command formatting (s15).

Pure filesystem; no tmux, pi, gh, docker, network or model calls.
"""

from __future__ import annotations

import asyncio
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

async def _drive_pushes(bot_mod, state, applications, ticks: int, delay: float = 0.01):
    """Run `_push_crew_wakes` for a bounded number of polls, then cancel it.

    The loop is infinite and marked no-cover, so the tests drive it directly. The
    loop sleeps 0.3s between polls, so a short real sleep lets it poll `ticks`
    times before the cancel lands.
    """
    task = asyncio.create_task(bot_mod._push_crew_wakes(applications, state))
    for _ in range(ticks):
        await asyncio.sleep(delay)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _stub_app(sent):
    class _Bot:
        async def send_message(self, chat_id, text):
            sent.append((chat_id, text))

    class _App:
        bot = _Bot()

    return _App()


def test_two_chats_on_one_workspace_each_receive_the_wake(tmp_path: Path, monkeypatch) -> None:
    """M1: `seen` was keyed by root, so a second chat on the same workspace was skipped."""
    import asyncio

    from clk_harness.integrations.telegram import bot as bot_mod

    base = tmp_path / "workspaces"
    ws = base / "shared"
    ws.mkdir(parents=True)
    monkeypatch.setenv("CLK_WORKSPACES_DIR", str(base))
    queue = ws / ".clk" / "state" / "crew"
    queue.mkdir(parents=True)
    (queue / "wake_queue.jsonl").write_text(
        json.dumps({"id": "e1", "kind": "WEDGE", "task": "t1", "from_state": "RUNNING"}) + "\n",
        encoding="utf-8",
    )
    from clk_harness.orchestration.crew.digest import set_mode

    set_mode(Paths(root=ws), afk=True, quiet=False)
    state = bot_mod.BotState(None, {1, 2}, workspace=None, activity_log=None, token="t")
    state.subscribers = {1, 2}
    state.chat_workspace = {1: "shared", 2: "shared"}

    sent = []
    asyncio.run(_drive_pushes(bot_mod, state, _stub_app(sent), 3, 0.05))

    assert [chat for chat, _ in sent] == [1, 2], sent


def test_a_restart_does_not_repush_the_backlog(tmp_path: Path, monkeypatch) -> None:
    """L1: `seen` starts empty on every start, so a restart replays the whole queue."""
    import asyncio

    from clk_harness.integrations.telegram import bot as bot_mod

    base = tmp_path / "workspaces"
    ws = base / "ws1"
    ws.mkdir(parents=True)
    monkeypatch.setenv("CLK_WORKSPACES_DIR", str(base))
    queue = ws / ".clk" / "state" / "crew"
    queue.mkdir(parents=True)
    (queue / "wake_queue.jsonl").write_text(
        json.dumps({"id": "e1", "kind": "WEDGE", "task": "t1", "from_state": "RUNNING"}) + "\n",
        encoding="utf-8",
    )
    from clk_harness.orchestration.crew.digest import set_mode

    set_mode(Paths(root=ws), afk=True, quiet=False)
    state = bot_mod.BotState(None, {1}, workspace=None, activity_log=None, token="t")
    state.subscribers = {1}
    state.chat_workspace = {1: "ws1"}

    first = []
    asyncio.run(_drive_pushes(bot_mod, state, _stub_app(first), 3, 0.05))
    second = []
    asyncio.run(_drive_pushes(bot_mod, state, _stub_app(second), 3, 0.05))

    assert len(first) == 1, first
    assert second == [], second


def test_a_failed_send_is_retried_on_the_next_start(tmp_path: Path, monkeypatch) -> None:
    """A send failure must leave the wake unseen, so a restart can deliver it."""
    import asyncio

    from clk_harness.integrations.telegram import bot as bot_mod

    base = tmp_path / "workspaces"
    ws = base / "ws1"
    ws.mkdir(parents=True)
    monkeypatch.setenv("CLK_WORKSPACES_DIR", str(base))
    queue = ws / ".clk" / "state" / "crew"
    queue.mkdir(parents=True)
    (queue / "wake_queue.jsonl").write_text(
        json.dumps({"id": "e1", "kind": "WEDGE", "task": "t1", "from_state": "RUNNING"}) + "\n",
        encoding="utf-8",
    )
    from clk_harness.orchestration.crew.digest import set_mode

    set_mode(Paths(root=ws), afk=True, quiet=False)
    state = bot_mod.BotState(None, {1}, workspace=None, activity_log=None, token="t")
    state.subscribers = {1}
    state.chat_workspace = {1: "ws1"}

    calls = 0

    class FlakyBot:
        async def send_message(self, chat_id, text):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("telegram down")

    class FlakyApp:
        bot = FlakyBot()

    asyncio.run(_drive_pushes(bot_mod, state, FlakyApp(), 3, 0.05))
    assert calls == 1, "the first attempt should have been made"
    sent = []
    asyncio.run(_drive_pushes(bot_mod, state, _stub_app(sent), 3, 0.05))
    assert len(sent) == 1, f"the failed wake was not retried: {sent}"


def test_record_seen_appends_one_line_per_event(tmp_path: Path) -> None:
    """`_record_seen` records one delivered event per chat without raising."""
    from clk_harness.integrations.telegram import bot as bot_mod

    path = tmp_path / "wake_seen.jsonl"
    bot_mod._record_seen(path, 7, "e1")
    bot_mod._record_seen(path, 7, "e2")
    bot_mod._record_seen(path, 8, "e1")

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert json.loads(lines[0]) == {"chat": 7, "id": "e1"}
    assert json.loads(lines[1]) == {"chat": 7, "id": "e2"}
    assert json.loads(lines[2]) == {"chat": 8, "id": "e1"}


def test_record_seen_trims_the_log_to_a_bounded_size(tmp_path: Path, monkeypatch) -> None:
    """The seen log is capped so it cannot grow without limit."""
    from clk_harness.integrations.telegram import bot as bot_mod

    monkeypatch.setattr(bot_mod, "_SEEN_LOG_MAX_LINES", 5)
    path = tmp_path / "wake_seen.jsonl"
    for i in range(8):
        bot_mod._record_seen(path, 1, f"e{i}")

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 5
    assert json.loads(lines[0])["id"] == "e3"
    assert json.loads(lines[-1])["id"] == "e7"


def test_a_permanently_failing_chat_is_not_retried_forever(tmp_path: Path, monkeypatch) -> None:
    """After repeated failures the chat is given up on instead of retried every poll."""
    import asyncio

    from clk_harness.integrations.telegram import bot as bot_mod

    base = tmp_path / "workspaces"
    ws = base / "ws1"
    ws.mkdir(parents=True)
    monkeypatch.setenv("CLK_WORKSPACES_DIR", str(base))
    queue = ws / ".clk" / "state" / "crew"
    queue.mkdir(parents=True)
    (queue / "wake_queue.jsonl").write_text(
        json.dumps({"id": "e1", "kind": "WEDGE", "task": "t1", "from_state": "RUNNING"}) + "\n",
        encoding="utf-8",
    )
    from clk_harness.orchestration.crew.digest import set_mode

    set_mode(Paths(root=ws), afk=True, quiet=False)
    state = bot_mod.BotState(None, {1}, workspace=None, activity_log=None, token="t")
    state.subscribers = {1}
    state.chat_workspace = {1: "ws1"}

    calls = 0

    class DeadBot:
        async def send_message(self, chat_id, text):
            nonlocal calls
            calls += 1
            raise RuntimeError("telegram down")

    class DeadApp:
        bot = DeadBot()

    real_sleep = asyncio.sleep

    async def _no_sleep(_seconds):
        await real_sleep(0)

    monkeypatch.setattr(bot_mod.asyncio, "sleep", _no_sleep)

    async def main():
        task = asyncio.create_task(bot_mod._push_crew_wakes(DeadApp(), state))
        for _ in range(50):
            await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(main())
    assert calls == 5, calls


def test_a_permanently_failing_chat_stops_within_the_same_pass(tmp_path: Path, monkeypatch) -> None:
    """Once a chat is given up, remaining queued wakes in the same pass are not tried."""
    import asyncio

    from clk_harness.integrations.telegram import bot as bot_mod

    base = tmp_path / "workspaces"
    ws = base / "ws1"
    ws.mkdir(parents=True)
    monkeypatch.setenv("CLK_WORKSPACES_DIR", str(base))
    queue = ws / ".clk" / "state" / "crew"
    queue.mkdir(parents=True)
    wake_lines = []
    for i in range(3):
        wake_lines.append(json.dumps({"id": f"e{i}", "kind": "WEDGE", "task": f"t{i}", "from_state": "RUNNING"}))
    (queue / "wake_queue.jsonl").write_text("\n".join(wake_lines) + "\n", encoding="utf-8")
    from clk_harness.orchestration.crew.digest import set_mode

    set_mode(Paths(root=ws), afk=True, quiet=False)
    state = bot_mod.BotState(None, {1}, workspace=None, activity_log=None, token="t")
    state.subscribers = {1}
    state.chat_workspace = {1: "ws1"}

    calls = 0

    class DeadBot:
        async def send_message(self, chat_id, text):
            nonlocal calls
            calls += 1
            raise RuntimeError("telegram down")

    class DeadApp:
        bot = DeadBot()

    real_sleep = asyncio.sleep

    async def _no_sleep(_seconds):
        await real_sleep(0)

    monkeypatch.setattr(bot_mod.asyncio, "sleep", _no_sleep)

    async def main():
        task = asyncio.create_task(bot_mod._push_crew_wakes(DeadApp(), state))
        for _ in range(50):
            await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(main())
    assert calls == 5, calls
