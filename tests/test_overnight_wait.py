"""Tests for overnight resilience (clk_harness.orchestration.overnight_wait)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from clk_harness.config import DEFAULT_CLK_CONFIG, Paths
from clk_harness.orchestration.agent.runner import AgentRunner
from clk_harness.orchestration.overnight import OvernightConfig, OvernightRun, load_end_state
from clk_harness.orchestration.overnight_wait import (
    InterruptHandler,
    OvernightForceStop,
    classify_error,
    parse_reset,
    wait_until,
)
from clk_harness.providers.base import AgentResponse

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git needed")


class FakeGit:
    def __init__(self, *, clean: bool = True, branch: str = "main") -> None:
        self.clean = clean
        self.branches = {branch: "abc123"}
        self.current = branch

    def is_repo(self) -> bool:
        return True

    def is_clean(self) -> bool:
        return self.clean

    def head_sha(self):  # noqa: ANN001
        return self.branches.get(self.current)

    def ensure_branch(self, branch: str) -> None:
        self.branches.setdefault(branch, "abc123")
        self.current = branch

    def diff_stat(self, base: str) -> str:
        return "fake"


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeSleep:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.calls: List[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        self.clock.advance(seconds)


class _FakeProvider:
    def __init__(self, responses: List[AgentResponse]) -> None:
        self._responses = list(responses)
        self.calls: List[Dict[str, Any]] = []

    def describe(self) -> str:
        return "fake"

    def invoke(self, req):  # noqa: ANN001
        self.calls.append({"agent": req.agent})
        if not self._responses:
            return AgentResponse(ok=True, text="(default)")
        return self._responses.pop(0)


def _make_runner(paths: Paths, provider: _FakeProvider) -> AgentRunner:
    agents_cfg = {
        "agents": {
            "qa": {"prompt": "qa.md", "provider": None, "role": "validator"},
            "ralph": {"prompt": "ralph.md", "provider": None, "role": "loop driver"},
            "engineer": {"prompt": "engineer.md", "provider": None, "role": "implementer"},
        }
    }
    providers_cfg = {"active": "fake", "providers": {"fake": {"type": "fake"}}}
    clk_cfg: Dict[str, Any] = json.loads(json.dumps(DEFAULT_CLK_CONFIG))
    clk_cfg["dry_run"] = False
    clk_cfg["provider_retry"] = {"max_retries": 0, "backoff_s": 0}
    runner = AgentRunner(paths, agents_cfg, providers_cfg, clk_cfg)
    runner.get_provider = lambda name=None: provider  # type: ignore[method-assign]
    return runner


class _FakeEval:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok

    def run(self):  # noqa: ANN001
        summary = "fake gate ok" if self.ok else "fake gate FAIL"
        return SimpleNamespace(ok=self.ok, summary=lambda: summary)


PLAN = "Improve widget rendering performance with memoization and tests."
ENG = "Memoize the widget tree and add unit tests for the cache."
QA = "Audited the widget changes; validation gates are green."


def _scripted(n: int) -> List[AgentResponse]:
    out = []
    for _ in range(n):
        out.append(AgentResponse(ok=True, text=PLAN))
        out.append(AgentResponse(ok=True, text=ENG))
        out.append(AgentResponse(ok=True, text=QA))
    return out


def test_parse_reset_variants() -> None:
    now = 1_700_000_000.0
    pm = parse_reset("Usage limit reached. Resets at 7:00 PM.", now)
    assert pm is not None and 0 < pm - now <= 24 * 3600
    local = datetime.fromtimestamp(pm).astimezone()
    assert (local.hour, local.minute) == (19, 0)

    assert parse_reset("Rate limit exceeded, retry in 90 seconds.", now) == now + 90
    assert parse_reset("Retry-After: 120", now) == now + 120
    assert parse_reset("reset 1700000600", now) == 1_700_000_600.0
    iso = datetime.fromtimestamp(now + 3600).astimezone().isoformat()
    assert abs(parse_reset(f"window ends {iso} try later", now) - (now + 3600)) < 2
    assert parse_reset("nothing matches here", now) is None


def test_usage_limit_waits_not_failure(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    clock = FakeClock()
    sleep = FakeSleep(clock)
    usage = AgentResponse(ok=False, text="", error="Usage limit reached, retry in 5 seconds.")
    provider = _FakeProvider([usage, usage, usage] + _scripted(3))
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="wait", max_iterations=4),
        runner=_make_runner(paths, provider),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
        clock=clock,
        sleep=sleep.__call__,
    )
    result = run.run(dry_run=True)
    assert result.status == "complete"
    assert result.iterations == 4
    assert any(call >= 5.0 for call in sleep.calls)


def test_wait_capped_then_abort(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    clock = FakeClock()
    sleep = FakeSleep(clock)
    future = datetime.fromtimestamp(clock.t + 10 * 3600).astimezone()
    err = f"Usage limit reached. Resets at {future:%I:%M %p}."
    usage = AgentResponse(ok=False, text="", error=err)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="cap", max_iterations=5, max_wait_h=8.0),
        runner=_make_runner(paths, _FakeProvider([usage] * 3)),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
        clock=clock,
        # Reset text is relative to the fake clock, so keep the wall with it.
        wall_clock=clock,
        sleep=sleep.__call__,
    )
    result = run.run(dry_run=True)
    assert result.status == "aborted"
    assert result.iterations == 1
    assert sleep.calls == []
    assert "max_wait_h" in result.reason or "cap" in result.reason


def test_permanent_error_aborts_immediately(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    bad = AgentResponse(ok=False, text="", error="Invalid API key provided.")
    provider = _FakeProvider([bad] * 9)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="perm", max_iterations=10),
        runner=_make_runner(paths, provider),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
    )
    result = run.run(dry_run=True)
    assert result.status == "aborted"
    assert result.iterations == 1
    assert "permanent" in result.reason


def test_first_interrupt_finishes_iteration(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    handler = InterruptHandler()
    handler.handle_sigint(None, None)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="stop", max_iterations=5),
        runner=_make_runner(paths, _FakeProvider(_scripted(2))),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
        interrupts=handler,
    )
    result = run.run(dry_run=True)
    assert result.iterations == 1
    assert result.status == "complete"
    assert load_end_state(paths, "stop")["status"] == "complete"
    assert "overnight/stop" in run.summary()


def test_second_interrupt_force_stops_and_writes_end_state(tmp_path: Path) -> None:
    killed: List[int] = []
    handler = InterruptHandler(kill_pg=killed.append)
    handler.note_pgid(12345)
    assert handler.handle_sigint(None, None) == "graceful"
    with pytest.raises(OvernightForceStop):
        handler.handle_sigint(None, None)
    assert killed == [12345]

    paths = Paths(tmp_path)
    forced = InterruptHandler()
    forced.handle_sigint(None, None)
    try:
        forced.handle_sigint(None, None)
    except OvernightForceStop:
        pass
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="force", max_iterations=5),
        runner=_make_runner(paths, _FakeProvider(_scripted(2))),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
        interrupts=forced,
    )
    result = run.run(dry_run=True)
    assert result.status == "aborted"
    assert "force" in result.reason
    assert load_end_state(paths, "force")["status"] == "aborted"


def test_force_marker_kills_a_blocked_provider_during_the_run(tmp_path: Path) -> None:
    """Red-first: a force STOP file kills the in-flight provider group while the run is blocked."""
    killed: List[int] = []
    handler = InterruptHandler(
        kill_pg=lambda pgid: (killed.append(pgid), os.killpg(pgid, signal.SIGKILL)),
        stop_file=tmp_path / "STOP",
    )
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    handler.note_pgid(proc.pid)

    class Blocked(_FakeProvider):
        def invoke(self, req):  # noqa: ANN001, ANN202
            (tmp_path / "STOP").write_text("force\n", encoding="utf-8")
            proc.wait()
            return AgentResponse(ok=False, text="", error="blocked")

    paths = Paths(tmp_path)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="blocked", max_iterations=3),
        runner=_make_runner(paths, Blocked([])),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
        interrupts=handler,
    )
    result = run.run(dry_run=True)
    assert result.status == "aborted"
    assert "force" in result.reason
    assert killed == [proc.pid]
    assert proc.poll() is not None


def test_wait_until_heartbeats_and_honors_stop() -> None:
    clock = FakeClock()
    beats: List[Any] = []
    polls = {"n": 0}

    def stop() -> bool:
        polls["n"] += 1
        return polls["n"] >= 2

    done = wait_until(
        clock.t + 1000,
        now=clock,
        sleep=FakeSleep(clock),
        heartbeat=lambda elapsed, remaining: beats.append((elapsed, remaining)),
        heartbeat_every=60.0,
        stop=stop,
    )
    assert done is False
    assert len(beats) >= 1


def test_classify_error_tiers() -> None:
    assert classify_error("Usage limit reached, resets at 7pm") == "usage_limit"
    assert classify_error("HTTP 429 too many requests", status=429) == "usage_limit"
    assert classify_error("connection reset by peer") == "retryable"
    assert classify_error("Invalid API key") == "permanent"
    assert classify_error("insufficient credit, add funds") == "permanent"
    assert classify_error("gate FAIL") == "unknown"


class _FakeProc:
    """Minimal stand-in for subprocess.Popen for run_streaming tests."""

    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.stdin = None
        self.stdout: List[str] = []
        self.stderr: List[str] = []

    def poll(self) -> int:
        return 0

    def kill(self) -> None:
        return None

    def wait(self, timeout: float | None = None) -> int:
        return 0


def test_spawn_tracking_isolates_group_and_registers_pgid(monkeypatch: Any) -> None:
    """Tracked provider spawns get their own process group, registered while alive and dropped on exit."""
    import clk_harness.providers.base as provider_base

    seen_kwargs: Dict[str, Any] = {}
    seen_during_poll: List[int] = []
    handler = InterruptHandler()

    class _ObservingProc(_FakeProc):
        def poll(self) -> int:
            seen_during_poll.extend(handler._pgids)
            return 0

    def _fake_popen(cmd: Any, **kwargs: Any) -> _FakeProc:
        seen_kwargs.update(kwargs)
        return _ObservingProc(pid=4242)

    monkeypatch.setattr(provider_base.subprocess, "Popen", _fake_popen)
    with provider_base.track_spawned_processes(handler.note_pgid, handler.forget_pgid):
        rc, _out, _err = provider_base.run_streaming(
            ["echo", "hi"], stdin_text=None, timeout_s=10
        )
    assert rc == 0
    assert seen_kwargs.get("start_new_session") is True
    assert 4242 in seen_during_poll
    # Unregistered once the child exits: no stale pgid left for killpg.
    assert handler._pgids == []


def test_failed_shutdown_keeps_pgid_tracked(monkeypatch: Any) -> None:
    """If shutdown fails and the child has not exited, its pgid stays tracked for force-stop."""
    import clk_harness.providers.base as provider_base

    class _StubbornProc(_FakeProc):
        def poll(self) -> int | None:
            return None

        def kill(self) -> None:
            raise PermissionError("cannot kill")

        def wait(self, timeout: float | None = None) -> int:
            raise subprocess.TimeoutExpired(cmd=["sleep"], timeout=timeout or 1)

    t = {"v": 0.0}

    def _fake_mono() -> float:
        t["v"] += 10.0
        return t["v"]

    monkeypatch.setattr(provider_base.subprocess, "Popen", lambda *a, **kw: _StubbornProc(pid=4242))
    monkeypatch.setattr(provider_base.time, "monotonic", _fake_mono)
    monkeypatch.setattr(provider_base.time, "sleep", lambda _s: None)
    monkeypatch.setattr(provider_base.os, "killpg", lambda _p, _s: (_ for _ in ()).throw(PermissionError("denied")))

    handler = InterruptHandler()
    with provider_base.track_spawned_processes(handler.note_pgid, handler.forget_pgid):
        rc, _out, _err = provider_base.run_streaming(
            ["sleep", "99"], stdin_text=None, timeout_s=5
        )
    assert rc == -1
    assert handler._pgids == [4242]


def test_delayed_exit_prunes_surviving_pgid_before_force_stop(monkeypatch: Any) -> None:
    """A surviving child whose exit arrives later is pruned before force-stop can signal a recycled PID."""
    import clk_harness.providers.base as provider_base

    class _DelayedExitProc(_FakeProc):
        def __init__(self, pid: int = 4242) -> None:
            super().__init__(pid=pid)
            self.exit_code: int | None = None

        def poll(self) -> int | None:
            return self.exit_code

        def kill(self) -> None:
            raise PermissionError("cannot kill")

        def wait(self, timeout: float | None = None) -> int:
            raise subprocess.TimeoutExpired(cmd=["sleep"], timeout=timeout or 1)

    proc = _DelayedExitProc(pid=4242)
    t = {"v": 0.0}

    def _fake_mono() -> float:
        t["v"] += 10.0
        return t["v"]

    monkeypatch.setattr(provider_base.subprocess, "Popen", lambda *a, **kw: proc)
    monkeypatch.setattr(provider_base.time, "monotonic", _fake_mono)
    monkeypatch.setattr(provider_base.time, "sleep", lambda _s: None)
    monkeypatch.setattr(provider_base.os, "killpg", lambda _p, _s: (_ for _ in ()).throw(PermissionError("denied")))

    killed: List[int] = []
    handler = InterruptHandler(kill_pg=killed.append)
    with provider_base.track_spawned_processes(handler.note_pgid, handler.forget_pgid):
        rc, _out, _err = provider_base.run_streaming(
            ["sleep", "99"], stdin_text=None, timeout_s=5
        )
    assert rc == -1
    # Still alive right after run_streaming returns: kept tracked.
    assert handler._pgids == [4242]

    # Child exits later: poll + force-stop must prune it and never signal 4242.
    proc.exit_code = 0
    assert handler.poll() is None
    assert handler._pgids == []
    assert handler.handle_sigint() == "graceful"
    with pytest.raises(OvernightForceStop):
        handler.handle_sigint()
    assert killed == []


def test_force_stop_kills_surviving_descendant_after_leader_exits() -> None:
    """When a session leader exits between interrupts while a descendant still runs, force-stop kills its group."""
    leader = _FakeProc(pid=4242)
    assert leader.poll() == 0
    killed: List[int] = []
    handler = InterruptHandler(kill_pg=killed.append, pgid_alive=lambda p: p == 4242)
    handler.note_pgid(leader.pid, leader)
    # No intervening handler.poll(); second interrupt must still signal the live descendant's group.
    assert handler.handle_sigint() == "graceful"
    with pytest.raises(OvernightForceStop):
        handler.handle_sigint()
    assert killed == [4242]


def test_force_kill_and_note_pgid_are_thread_safe() -> None:
    """The watcher thread must not miss a group the main thread notes while it kills."""
    killed: List[int] = []
    handler = InterruptHandler(kill_pg=killed.append)
    handler.note_pgid(1)
    # Simulate the watcher holding a snapshot while note_pgid appends concurrently.
    import threading

    started = threading.Event()

    def watch() -> None:
        started.set()
        handler._force_kill()

    t = threading.Thread(target=watch)
    t.start()
    started.wait(timeout=5)
    for i in range(2, 40):
        handler.note_pgid(i)
    t.join(timeout=5)
    # Every group noted before the kill ran must be killed; groups noted after are the caller's.
    assert set(killed) <= {i for i in range(1, 40)}, killed
    assert 1 in killed
    # The two threads share one lock, so the prune and the note cannot interleave.
    assert isinstance(handler._lock, type(threading.RLock()))


def test_force_marker_before_any_pgid_kills_a_provider_spawned_later() -> None:
    """A force STOP written before the first provider is spawned must not be lost."""
    import time

    killed: List[int] = []
    handler = InterruptHandler(kill_pg=killed.append)
    handler.poll = lambda: "force"  # type: ignore[method-assign]
    handler.start_watching()
    # Give the watcher time to consume the marker while no pgid is tracked.
    time.sleep(0.2)
    # The provider group is noted only after the marker was consumed; the watcher
    # must still be watching, or this group runs to completion.
    handler.note_pgid(7)
    time.sleep(0.4)
    handler.stop_watching()
    assert handler.force_requested is True
    assert 7 in killed


def test_next_clock_time_month_end() -> None:
    """Clock-time resets rolling past midnight work on the last day of a month."""
    from clk_harness.orchestration.overnight_wait import _next_clock_time

    jan31 = datetime(2024, 1, 31, 23, 45).astimezone().timestamp()
    assert _next_clock_time(23, 30, jan31) == datetime(2024, 2, 1, 23, 30).astimezone().timestamp()
    feb29 = datetime(2024, 2, 29, 23, 45).astimezone().timestamp()
    assert _next_clock_time(23, 30, feb29) == datetime(2024, 3, 1, 23, 30).astimezone().timestamp()


def test_absolute_reset_uses_wall_clock(tmp_path: Path) -> None:
    """An epoch reset is measured against the wall clock, not monotonic uptime."""
    paths = Paths(tmp_path)
    mono = FakeClock(start=100.0)
    wall = FakeClock(start=1_700_000_000.0)
    sleep = FakeSleep(mono)
    usage = AgentResponse(ok=False, text="", error=f"Usage limit reached. reset {int(wall.t + 120)}.")
    provider = _FakeProvider([usage] + _scripted(1))
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="wall", max_iterations=2),
        runner=_make_runner(paths, provider),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
        clock=mono,
        wall_clock=wall,
        sleep=sleep.__call__,
    )
    result = run.run(dry_run=True)
    assert result.status == "complete"
    assert 115 <= sum(sleep.calls) <= 125


def test_bare_hourly_is_not_a_usage_limit() -> None:
    """Only an hourly/daily LIMIT names a usage window; bare 'hourly' does not."""
    assert classify_error("hourly digest of runs") != "usage_limit"
    assert classify_error("Usage limit reached: hourly limit") == "usage_limit"
    assert classify_error("daily limit exceeded") == "usage_limit"


def test_overnight_run_registers_provider_spawns(tmp_path: Path) -> None:
    """A provider spawn during a real OvernightRun lands in the run's handler."""
    import clk_harness.providers.base as provider_base

    paths = Paths(tmp_path)
    clock = FakeClock()
    sleep = FakeSleep(clock)

    class _SpawningProvider(_FakeProvider):
        def invoke(self, req):  # noqa: ANN001
            hook = provider_base.current_spawn_hook()
            if hook is not None:
                hook[0](4242)
            return super().invoke(req)

    provider = _SpawningProvider(_scripted(1))
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="spawnreg", max_iterations=1),
        runner=_make_runner(paths, provider),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
        clock=clock,
        sleep=sleep.__call__,
    )
    result = run.run(dry_run=True)
    assert result.status == "complete"
    assert run.interrupts._pgids == [4242]


def test_graceful_interrupt_shortens_usage_wait(tmp_path: Path) -> None:
    """A graceful SIGINT arriving mid usage-wait ends the wait instead of sleeping it out."""
    paths = Paths(tmp_path)
    clock = FakeClock()

    class _InterruptMidWait(FakeSleep):
        fired = False

        def __call__(self, seconds: float) -> None:
            super().__call__(seconds)
            if not self.fired:
                self.fired = True
                run.interrupts.handle_sigint()

    sleep = _InterruptMidWait(clock)
    usage = AgentResponse(ok=False, text="", error="Usage limit reached, retry in 3600 seconds.")
    provider = _FakeProvider([usage] + _scripted(2))
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="gracewait", max_iterations=2),
        runner=_make_runner(paths, provider),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
        clock=clock,
        sleep=sleep.__call__,
    )
    result = run.run(dry_run=True)
    assert result.status == "complete"
    assert sum(sleep.calls) < 3600
