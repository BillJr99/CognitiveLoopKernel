"""Tests for the wedge ladder and alarm (s12).

Pure filesystem and fakes; no git, tmux, pi, gh, docker, network or model calls.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from clk_harness.config import Paths
from clk_harness.orchestration.crew.state import create_task, task_dir
from clk_harness.orchestration.crew.wedge import (
    COMMAND_TIMEOUT_S,
    WedgeLadder,
    notify,
)


def _config(**overrides):
    crew = {
        "busy_turn_max_s": 10.0,
        "wedge_max": 3,
        "wedge_alarm_window_s": 60.0,
        "wedge_alarm": ["log"],
    }
    crew.update(overrides)
    return {"crew": crew}


def _ladder(paths: Paths, now: list, alarms: list, **overrides) -> WedgeLadder:
    return WedgeLadder(
        paths,
        config=_config(**overrides),
        now=lambda: now[0],
        notify_fn=lambda summary, channels, runner: alarms.append(
            {"summary": summary, "channels": list(channels), "runner": runner}
        ),
    )


def _wedged_ages():
    return {"heartbeat_age": 50.0, "worktree_age": 60.0, "output_age": 70.0}


def test_ladder_counts_and_terminal_state(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    task = create_task(paths, "t1", title="wedged task")
    alarms: list = []
    ladder = _ladder(paths, [100.0], alarms)

    first = ladder.check(task, **_wedged_ages())
    assert first is not None
    assert first["count"] == 1
    assert first["terminal"] is False

    second = ladder.check(task, **_wedged_ages())
    assert second is not None
    assert second["count"] == 2
    assert second["terminal"] is False

    third = ladder.check(task, **_wedged_ages())
    assert third is not None
    assert third["count"] == 3
    assert third["terminal"] is True

    status_log = (task_dir(paths, "t1") / "status.log").read_text(encoding="utf-8")
    assert "PERMANENTLY_WEDGED" in status_log
    assert ladder.check(task, **_wedged_ages()) is None


def test_alarm_rate_limited_one_per_window(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    task = create_task(paths, "t1", title="wedged task")
    alarms: list = []
    now = [100.0]
    ladder = _ladder(paths, now, alarms)

    ladder.check(task, **_wedged_ages())
    now[0] = 110.0
    ladder.check(task, **_wedged_ages())
    assert len(alarms) == 1

    now[0] = 161.0
    ladder.check(task, **_wedged_ages())
    assert len(alarms) == 2


def test_command_channel_timeout_does_not_block() -> None:
    calls: list = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout"))

    attempted = notify("wedge summary", ["command:/bin/echo"], runner)

    assert attempted == ["command:/bin/echo"]
    assert calls == [
        (["/bin/echo", "wedge summary"], {"input": b"wedge summary", "timeout": COMMAND_TIMEOUT_S})
    ]
    # log and none never start a process.
    assert notify("quiet", ["log", "none"], runner) == []


def test_no_auto_kill(tmp_path: Path, monkeypatch) -> None:
    paths = Paths(tmp_path)
    task = create_task(paths, "t1", title="wedged task")
    killed: list = []
    monkeypatch.setattr(os, "kill", lambda *a, **k: killed.append((a, k)))
    alarms: list = []
    ladder = _ladder(paths, [100.0], alarms, wedge_alarm=["none"])

    for _ in range(6):
        event = ladder.check(task, **_wedged_ages())
        assert event is None or "kill" not in event["kind"]

    assert killed == []
