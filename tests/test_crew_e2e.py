"""End-to-end tests for the crew and overnight layers (s23).

Only fakes: no tmux, pi, gh, docker, network or model call. A real git binary
runs in tmp repos where a test needs a merge. The launcher, backend, provider
and evaluator are stubs; the watcher's liveness probe is a lambda.

The crew and overnight behaviour tests are regression tests for code already
merged in s01-s22, so they pass against the parent. Only the README attribution
test and ``test_e2e_parallel_overlap_survives_a_late_thread`` are red before
their change.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from clk_harness.config import DEFAULT_CLK_CONFIG, Paths
from clk_harness.orchestration import sandbox
from clk_harness.orchestration.agent.runner import AgentRunner
from clk_harness.orchestration.crew import digest, runner, state, watcher
from clk_harness.orchestration.crew.backends import Backend, BackendHandle
from clk_harness.orchestration.overnight import (
    OvernightConfig,
    OvernightRun,
    load_end_state,
    start_overnight_task,
)
from clk_harness.providers.base import AgentResponse


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if out.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {out.stderr}")
    return out.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    if shutil.which("git") is None:
        pytest.skip("git needed")
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "base")
    return root


def _paths(repo: Path) -> Paths:
    return Paths(root=repo)


def _plan_file(paths: Paths) -> Path:
    return paths.state / "crew" / "plan.json"


def _write_plan(paths: Paths, slices: List[Dict[str, Any]]) -> None:
    path = _plan_file(paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"slices": slices}), encoding="utf-8")


class FakeBackend(Backend):
    kind = "fake"

    def __init__(self) -> None:
        self.handles: Dict[str, BackendHandle] = {}

    def available(self) -> bool:
        return True

    def spawn(self, task_id, cmd, cwd, env=None) -> BackendHandle:  # noqa: ANN001
        handle = BackendHandle(kind=self.kind, task_id=task_id)
        self.handles[task_id] = handle
        return handle

    def alive(self, handle) -> bool:  # noqa: ANN001
        return False

    def send_text(self, handle, text) -> None:  # noqa: ANN001
        pass

    def capture_tail(self, handle) -> str:  # noqa: ANN001
        return ""

    def kill(self, handle) -> None:  # noqa: ANN001
        pass


class FakeLauncher:
    """Commits one file per slice and writes the DONE marker, tracking concurrency."""

    kind = "fake"

    def __init__(
        self,
        repo: Path,
        paths: Paths,
        *,
        delay: float = 0.0,
        barrier: Optional[threading.Barrier] = None,
    ) -> None:
        self.repo = repo
        self.paths = paths
        self.delay = delay
        self.barrier = barrier
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()

    def command_for(self, task):  # noqa: ANN001
        return ["python", "-c", "pass"]

    def launch(self, task, *, backend, paths=None, brief_path=None, policy=None):  # noqa: ANN001
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        if self.barrier is not None:
            # Both launch paths register before either proceeds, so a late thread cannot
            # make the concurrency sample read 1.
            self.barrier.wait()
        handle = backend.spawn(task.id, ["python", "-c", "pass"], task.worktree, {})
        try:
            if self.delay:
                time.sleep(self.delay)
            wt = Path(task.worktree)
            (wt / f"{task.id}.txt").write_text(task.id + "\n", encoding="utf-8")
            _git(wt, "add", ".")
            _git(wt, "commit", "-m", f"crew {task.id}")
            (self.paths.state / "crew" / task.id / "DONE").write_text("done\n", encoding="utf-8")
        finally:
            with self.lock:
                self.active -= 1
        return handle


class SlowFirstLauncher(FakeLauncher):
    """Delays one slice before it registers, so a late thread hides the overlap."""

    def launch(self, task, *, backend, paths=None, brief_path=None, policy=None):  # noqa: ANN001
        if task.id == "alpha":
            time.sleep(0.2)
        return super().launch(
            task, backend=backend, paths=paths, brief_path=brief_path, policy=policy
        )


def _runner(repo: Path, paths: Paths, launcher, **kw) -> runner.CrewRunner:  # noqa: ANN001
    return runner.CrewRunner(
        paths, None, launcher=launcher, backend=kw.pop("backend", FakeBackend()),
        gauntlet=kw.pop("gauntlet", lambda wt: []), **kw,
    )


# ---- overnight fakes ----------------------------------------------------------------------------


class _FakeProvider:
    """Provider stub yielding pre-canned responses in order."""

    def __init__(self, responses: List[AgentResponse]) -> None:
        self._responses = list(responses)
        self.calls: List[Dict[str, Any]] = []

    def describe(self) -> str:
        return "fake"

    def invoke(self, req):  # noqa: ANN001
        self.calls.append({"agent": req.agent, "prompt": req.prompt or ""})
        if not self._responses:
            return AgentResponse(ok=True, text="(default)")
        return self._responses.pop(0)


def _make_runner(paths: Paths, provider: _FakeProvider) -> AgentRunner:
    agents_cfg = {
        "agents": {
            "chief": {"prompt": "chief.md", "provider": None, "role": "casting director"},
            "qa": {"prompt": "qa.md", "provider": None, "role": "validator"},
            "ralph": {"prompt": "ralph.md", "provider": None, "role": "loop driver"},
            "engineer": {"prompt": "engineer.md", "provider": None, "role": "implementer"},
        }
    }
    providers_cfg = {"active": "fake", "providers": {"fake": {"type": "fake"}}}
    clk_cfg: Dict[str, Any] = json.loads(json.dumps(DEFAULT_CLK_CONFIG))
    clk_cfg["dry_run"] = False
    clk_cfg["provider_retry"] = {"max_retries": 0, "backoff_s": 0}
    agent_runner = AgentRunner(paths, agents_cfg, providers_cfg, clk_cfg)
    agent_runner.get_provider = lambda name=None: provider  # type: ignore[method-assign]
    return agent_runner


class _FakeEval:
    """Evaluator stub; optionally touches a file so a real commit can land."""

    def __init__(self, ok: bool = True, touch: Path | None = None) -> None:
        self.ok = ok
        self.touch = touch
        self.root = touch.parent if touch is not None else None
        self.calls = 0

    def run(self):  # noqa: ANN001
        self.calls += 1
        if self.touch is not None:
            (Path(self.root) / self.touch.name).write_text(f"generated {self.calls}\n", encoding="utf-8")
        summary = "fake gate ok" if self.ok else "fake gate FAIL"
        return SimpleNamespace(ok=self.ok, summary=lambda: summary)


class FakeGit:
    """In-memory git surface; no git binary needed."""

    def __init__(self, *, clean: bool = True, branch: str = "main") -> None:
        self.clean = clean
        self.branches = {branch: "abc123"}
        self.current = branch
        self.calls: List[Any] = []

    def is_repo(self) -> bool:
        return True

    def is_clean(self) -> bool:
        return self.clean

    def head_sha(self):  # noqa: ANN001
        return self.branches.get(self.current)

    def current_branch(self):  # noqa: ANN001
        return self.current

    def ensure_branch(self, branch: str) -> None:
        self.calls.append(("ensure_branch", branch))
        self.branches.setdefault(branch, self.branches.get(self.current, "abc123"))
        self.current = branch

    def has_changes(self) -> bool:
        return False

    def diff_stat(self, base: str) -> str:
        return f" 1 file changed (fake diff vs {base[:7]})"


class FakeClock:
    def __init__(self, step: float = 0.0) -> None:
        self.t = 1000.0
        self.step = step

    def __call__(self) -> float:
        self.t += self.step
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _scripted(n: int, tokens: int = 50) -> List[AgentResponse]:
    plan = "Improve widget rendering performance with memoization and tests."
    eng = "Memoize the widget tree and add unit tests for the cache."
    qa = "Audited the widget changes; validation gates are green."
    out = []
    for _ in range(n):
        out.append(AgentResponse(ok=True, text=plan, usage={"total_tokens": tokens}))
        out.append(AgentResponse(ok=True, text=eng, usage={"total_tokens": tokens}))
        out.append(AgentResponse(ok=True, text=qa, usage={"total_tokens": tokens}))
    return out


# ---- tests --------------------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("git") is None, reason="git needed")
def test_e2e_parallel_two_slices_merge(repo: Path) -> None:
    paths = _paths(repo)
    launcher = FakeLauncher(repo, paths, delay=0.05, barrier=threading.Barrier(2, timeout=10))
    r = _runner(repo, paths, launcher, max_parallel=2)
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["a.txt"]},
        {"id": "beta", "objective": "beta", "files": ["b.txt"]},
    ])
    out = r.maybe_run()
    assert launcher.max_active == 2
    assert out == ["merged", "merged"]
    assert (repo / "alpha.txt").read_text(encoding="utf-8") == "alpha\n"
    assert (repo / "beta.txt").read_text(encoding="utf-8") == "beta\n"

    # The merge writes MERGED; a crewmate's own report is the DONE marker.
    for task_id in ("alpha", "beta"):
        state.append_status(paths, task_id, "DONE", "slice merged")
    events = watcher.Watcher(paths, alive_fn=lambda task: True).tick()
    done = [event for event in events if event.get("kind") == "done"]
    assert {event["task_id"] for event in done} == {"alpha", "beta"}
    finished = {entry["id"] for entry in digest.bearings(paths).recently_done}
    assert {"alpha", "beta"} <= finished


@pytest.mark.skipif(shutil.which("git") is None, reason="git needed")
def test_e2e_parallel_overlap_survives_a_late_thread(repo: Path) -> None:
    """The two slices overlap even when one launch thread registers late.

    ``max_active`` is a timing sample, so a slice that starts after the other
    has already finished reads 1. The launcher's barrier makes the overlap a
    guarantee instead of a race.
    """
    paths = _paths(repo)
    launcher = SlowFirstLauncher(repo, paths, barrier=threading.Barrier(2, timeout=10))
    r = _runner(repo, paths, launcher, max_parallel=2)
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["a.txt"]},
        {"id": "beta", "objective": "beta", "files": ["b.txt"]},
    ])
    out = r.maybe_run()
    assert launcher.max_active == 2
    assert out == ["merged", "merged"]


@pytest.mark.skipif(shutil.which("git") is None, reason="git needed")
def test_e2e_disabled_matches_single_loop(repo: Path) -> None:
    paths = _paths(repo)
    launcher = FakeLauncher(repo, paths)
    r = _runner(repo, paths, launcher, enabled=False)
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["a.txt"]},
        {"id": "beta", "objective": "beta", "files": ["b.txt"]},
    ])
    assert r.maybe_run() is None
    assert launcher.max_active == 0
    assert not (repo / "alpha.txt").exists()
    assert not (repo / "beta.txt").exists()


def test_e2e_overnight_fake_provider_fake_docker(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sandbox, "in_container", lambda **kw: False)
    paths = Paths(tmp_path)
    provider = _FakeProvider(_scripted(2))
    agent_runner = _make_runner(paths, provider)
    seen: Dict[str, Any] = {}

    def launch(worker: Paths) -> OvernightRun:
        run = OvernightRun(
            worker,
            OvernightConfig(run_name="e2e-night", max_iterations=2),
            runner=agent_runner,
            evaluator=_FakeEval(ok=True),
            git=FakeGit(),
            clock=FakeClock(),
        )
        seen["run"] = run
        return run

    result = start_overnight_task(
        paths, "e2e-night", "run-e2e", "Ship the widget memoization work", None,
        True, launch, docker=True,
    )
    assert result.run(dry_run=True).status == "complete"
    assert load_end_state(paths, "e2e-night")["status"] == "complete"
    assert seen["run"].git.current_branch() == "overnight/e2e-night"


def test_readme_cites_firstmate_and_gnhf() -> None:
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    assert "firstmate" in readme
    assert "gnhf" in readme
    assert "Kun Chen" in readme
    assert "https://github.com/kunchenguid/firstmate" in readme
    assert "https://github.com/kunchenguid/gnhf" in readme
