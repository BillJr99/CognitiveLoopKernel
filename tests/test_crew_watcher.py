"""Tests for the zero-token crew watcher (s11).

Pure filesystem and fake clock; no git, tmux, pi, gh, docker, network or model calls.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

from clk_harness.config import Paths
from clk_harness.orchestration.crew import markers
from clk_harness.orchestration.crew.state import create_task, load_task
from clk_harness.orchestration.crew.watcher import Watcher, drain_wakes


def _wake_path(paths: Paths) -> Path:
    return paths.state / "crew" / "wake_queue.jsonl"


def _triage_path(paths: Paths) -> Path:
    return paths.state / "crew" / "watch_triage.log"


def _read_wakes(paths: Paths) -> list:
    path = _wake_path(paths)
    if not path.is_file():
        return []
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    import json

    return [json.loads(line) for line in lines]


def test_done_marker_emits_one_wake_only(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    create_task(paths, "t1", title="done task")
    markers.write_marker(paths, "t1", "DONE", "finished")
    watcher = Watcher(paths, alive_fn=lambda task: True, now=lambda: 100.0)
    watcher.tick()
    watcher.tick()
    wakes = _read_wakes(paths)
    assert len(wakes) == 1
    assert wakes[0]["task_id"] == "t1"
    assert wakes[0]["kind"] == "done"


def test_dead_backend_emits_dead_wake(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    create_task(paths, "t1", title="dead task")
    watcher = Watcher(paths, alive_fn=lambda task: False, now=lambda: 100.0)
    watcher.tick()
    wakes = _read_wakes(paths)
    assert len(wakes) == 1
    assert wakes[0]["kind"] == "dead"


def test_stale_after_heartbeat_gap(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    create_task(paths, "t1", title="stale task")
    hb = markers.heartbeat(paths, "t1")
    os.utime(hb, (100.0, 100.0))
    watcher = Watcher(paths, alive_fn=lambda task: True, now=lambda: 200.0, heartbeat_s=10.0)
    watcher.tick()
    wakes = _read_wakes(paths)
    assert len(wakes) == 1
    assert wakes[0]["kind"] == "stale"


def test_benign_tick_logs_triage_not_wake(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    create_task(paths, "t1", title="running task")
    hb = markers.heartbeat(paths, "t1")
    os.utime(hb, (100.0, 100.0))
    watcher = Watcher(paths, alive_fn=lambda task: True, now=lambda: 101.0, heartbeat_s=10.0)
    watcher.tick()
    assert _read_wakes(paths) == []
    assert _triage_path(paths).is_file()
    assert _triage_path(paths).read_text(encoding="utf-8").strip()
    assert watcher._classified_counts["running"] == 1


def test_watcher_makes_no_provider_call(tmp_path: Path, monkeypatch) -> None:
    import clk_harness.providers as providers

    calls = []
    monkeypatch.setattr(
        providers, "available_providers", lambda *a, **k: calls.append("called") or []
    )
    paths = Paths(tmp_path)
    create_task(paths, "t1", title="benign")
    markers.heartbeat(paths, "t1")
    os.utime(markers._marker_path(paths, "t1", "HEARTBEAT"), (100.0, 100.0))
    watcher = Watcher(paths, alive_fn=lambda task: True, now=lambda: 101.0, heartbeat_s=10.0)
    watcher.tick()
    assert calls == []


def test_start_reconciles(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    create_task(paths, "dead", title="dead")
    watcher = Watcher(paths, alive_fn=lambda task: False, now=lambda: 100.0)
    stop = threading.Event()
    stop.set()
    watcher.run(stop)
    assert load_task(paths, "dead").status == "dead"
    log = (paths.state / "crew" / "dead" / "status.log").read_text(encoding="utf-8")
    assert "DEAD" in log
