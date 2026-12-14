"""Tests for overnight resilience (clk_harness.orchestration.overnight_wait)."""

from __future__ import annotations

import json
import shutil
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
from clk_harness.orchestration.sandbox import (
    SandboxRefused,
    in_container,
    require_container,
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


def test_refused_outside_container(tmp_path: Path, monkeypatch) -> None:
    import clk_harness.orchestration.sandbox as sandbox_mod

    monkeypatch.delenv("CLK_IN_CONTAINER", raising=False)
    monkeypatch.delenv("CLK_OVERNIGHT_UNSANDBOXED", raising=False)
    missing = str(tmp_path / "nope")
    monkeypatch.setattr(sandbox_mod, "MARKER_FILE", missing)
    assert in_container(dockerenv_path=missing) is False
    with pytest.raises(SandboxRefused):
        require_container(dockerenv_path=missing)
    paths = Paths(tmp_path)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="ref"),
        runner=_make_runner(paths, _FakeProvider(_scripted(1))),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
    )
    with pytest.raises(SandboxRefused):
        run.run()


def test_allowed_with_marker(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLK_IN_CONTAINER", "1")
    assert in_container() is True
    assert require_container() is None
    monkeypatch.delenv("CLK_IN_CONTAINER")
    marker = tmp_path / "dockerenv"
    marker.write_text("", encoding="utf-8")
    assert in_container(dockerenv_path=str(marker)) is True
    assert require_container(dockerenv_path=str(marker)) is None


def _unsandboxed_run(
    tmp_path: Path, run_name: str, *, allow_unsandboxed: bool
) -> Paths:
    paths = Paths(tmp_path)
    bad = [AgentResponse(ok=False, text="", error="plain failure")] * 9
    run = OvernightRun(
        paths,
        OvernightConfig(run_name=run_name, max_iterations=3, allow_unsandboxed=allow_unsandboxed),
        runner=_make_runner(paths, _FakeProvider(bad)),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
    )
    result = run.run(dry_run=False)
    assert result.status == "aborted"  # 3 ordinary failures, no usage wait
    return paths


def test_override_flag_allows_and_records_warning(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("CLK_IN_CONTAINER", raising=False)
    monkeypatch.delenv("CLK_OVERNIGHT_UNSANDBOXED", raising=False)
    paths = _unsandboxed_run(tmp_path, "ovr", allow_unsandboxed=True)
    notes = (paths.state / "overnight" / "ovr" / "notes.md").read_text(encoding="utf-8")
    assert "UNSANDBOXED" in notes
    assert load_end_state(paths, "ovr")["unsandboxed_override"] is not None


def test_override_env_allows_and_records_warning(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("CLK_IN_CONTAINER", raising=False)
    monkeypatch.setenv("CLK_OVERNIGHT_UNSANDBOXED", "1")
    paths = _unsandboxed_run(tmp_path, "ovr2", allow_unsandboxed=False)
    notes = (paths.state / "overnight" / "ovr2" / "notes.md").read_text(encoding="utf-8")
    assert "UNSANDBOXED" in notes
    assert load_end_state(paths, "ovr2")["unsandboxed_override"] is not None


def test_dockerfile_sets_marker_and_nonroot() -> None:
    text = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(encoding="utf-8")
    assert "CLK_IN_CONTAINER=1" in text
    users = [
        line.split()[1]
        for line in text.splitlines()
        if line.strip().startswith("USER ")
    ]
    assert users and users[-1] not in ("root", "0")
    assert "clk" in text
    assert "useradd" in text and ("-m" in text or "-d" in text)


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
