"""Tests for the overnight hands-off loop core (clk_harness.orchestration.overnight)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from clk_harness.config import DEFAULT_CLK_CONFIG, Paths
from clk_harness.orchestration.agent.runner import AgentRunner
from clk_harness.orchestration.overnight import (
    OvernightConfig,
    OvernightError,
    OvernightRun,
    load_end_state,
)
from clk_harness.providers.base import AgentResponse

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git needed")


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
    runner = AgentRunner(paths, agents_cfg, providers_cfg, clk_cfg)
    runner.get_provider = lambda name=None: provider  # type: ignore[method-assign]
    return runner


class _FakeEval:
    """Evaluator stub; optionally touches a file so a real commit can land."""

    def __init__(self, ok: bool = True, touch: Path | None = None) -> None:
        self.ok = ok
        self.touch = touch
        # Like a real evaluator: work happens under ``root``, which the loop
        # rebinds to the experiment worktree for each step.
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


PLAN = "Improve widget rendering performance with memoization and tests."
ENG = "Memoize the widget tree and add unit tests for the cache."
QA = "Audited the widget changes; validation gates are green."


def _scripted(n: int, tokens: int = 50) -> List[AgentResponse]:
    out = []
    for _ in range(n):
        out.append(AgentResponse(ok=True, text=PLAN, usage={"total_tokens": tokens}))
        out.append(AgentResponse(ok=True, text=ENG, usage={"total_tokens": tokens}))
        out.append(AgentResponse(ok=True, text=QA, usage={"total_tokens": tokens}))
    return out


def _repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)
    (root / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)


def test_three_consecutive_failures_abort(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    provider = _FakeProvider(_scripted(3))
    runner = _make_runner(paths, provider)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="abort", max_iterations=10),
        runner=runner,
        evaluator=_FakeEval(ok=False),
        git=FakeGit(),
    )
    result = run.run(dry_run=True)
    assert result.status == "aborted"
    assert "consecutive" in result.reason
    assert result.iterations == 3
    state = load_end_state(paths, "abort")
    assert state["status"] == "aborted"
    assert state["iterations"] == 3


def test_notes_injected_next_prompt(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    provider = _FakeProvider(_scripted(2))
    runner = _make_runner(paths, provider)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="notes", max_iterations=2),
        runner=runner,
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
    )
    run.run(dry_run=True)
    ralph_prompts = [c["prompt"] for c in provider.calls if c["agent"] == "ralph"]
    assert len(ralph_prompts) == 2
    assert "iter 1" not in ralph_prompts[0]
    assert "iter 1" in ralph_prompts[1]


def test_caps_stop_iterations_tokens_hours(tmp_path: Path) -> None:
    paths = Paths(tmp_path)

    capped = OvernightRun(
        paths,
        OvernightConfig(run_name="cap-iter", max_iterations=2),
        runner=_make_runner(paths, _FakeProvider(_scripted(2))),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
    )
    assert capped.run(dry_run=True).iterations == 2

    tokens = OvernightRun(
        paths,
        OvernightConfig(run_name="cap-tok", max_iterations=10, max_tokens=200),
        runner=_make_runner(paths, _FakeProvider(_scripted(4))),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
    )
    tok_result = tokens.run(dry_run=True)
    assert tok_result.iterations == 2
    assert "token" in tok_result.reason

    hours = OvernightRun(
        paths,
        OvernightConfig(run_name="cap-hrs", max_iterations=10, max_hours=1 / 3600),
        runner=_make_runner(paths, _FakeProvider(_scripted(4))),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
        clock=FakeClock(step=2.0),
    )
    hrs_result = hours.run(dry_run=True)
    assert hrs_result.iterations == 1
    assert "hour" in hrs_result.reason or "time" in hrs_result.reason


def test_persistent_provider_failure_aborts(tmp_path: Path) -> None:
    bad = [AgentResponse(ok=False, text="", error="connection reset")] * 9
    paths = Paths(tmp_path)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="boom", max_iterations=10),
        runner=_make_runner(paths, _FakeProvider(bad)),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
    )
    result = run.run(dry_run=True)
    assert result.status == "aborted"
    assert result.iterations == 3
    state = load_end_state(paths, "boom")
    assert state["status"] == "aborted"


def test_evaluator_error_aborts_and_records(tmp_path: Path) -> None:
    class ExplodingEval(_FakeEval):
        def run(self):  # noqa: ANN001
            raise RuntimeError("gate exploded")

    paths = Paths(tmp_path)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="bang", max_iterations=5),
        runner=_make_runner(paths, _FakeProvider(_scripted(2))),
        evaluator=ExplodingEval(),
        git=FakeGit(),
    )
    with pytest.raises(RuntimeError, match="gate exploded"):
        run.run(dry_run=True)
    state = load_end_state(paths, "bang")
    assert state["status"] == "aborted"
    assert "provider error" in state["reason"]


def test_end_state_written_and_resume_picks_branch(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    git = FakeGit()
    first = OvernightRun(
        paths,
        OvernightConfig(run_name="resume", max_iterations=1),
        runner=_make_runner(paths, _FakeProvider(_scripted(1))),
        evaluator=_FakeEval(ok=True),
        git=git,
    )
    first.run(dry_run=True)
    state = load_end_state(paths, "resume")
    assert state["branch"] == "overnight/resume"
    assert state["iterations"] == 1

    second = OvernightRun(
        paths,
        OvernightConfig(run_name="resume", max_iterations=1),
        runner=_make_runner(paths, _FakeProvider(_scripted(1))),
        evaluator=_FakeEval(ok=True),
        git=git,
    )
    second.run(dry_run=True)
    assert git.current == "overnight/resume"
    assert ("ensure_branch", "overnight/resume") in git.calls


def test_summary_has_review_commands(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="summ", max_iterations=1),
        runner=_make_runner(paths, _FakeProvider(_scripted(1))),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
    )
    run.run(dry_run=True)
    text = run.summary()
    assert "overnight/summ" in text
    assert "git diff" in text
    assert "git log" in text
    assert "1" in text


@needs_git
def test_dirty_tree_refused(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    _repo(root)
    (root / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
    paths = Paths(root)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="dirty"),
        runner=_make_runner(paths, _FakeProvider(_scripted(1))),
        evaluator=_FakeEval(ok=True),
    )
    with pytest.raises(OvernightError, match="dirty"):
        run.run()
    out = subprocess.run(
        ["git", "branch", "--list", "overnight/*"],
        cwd=root, capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == ""


@needs_git
def test_success_commits_and_appends_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLK_IN_CONTAINER", "1")
    root = tmp_path / "proj"
    _repo(root)
    paths = Paths(root)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="e2e", max_iterations=2),
        runner=_make_runner(paths, _FakeProvider(_scripted(2))),
        evaluator=_FakeEval(ok=True, touch=root / "feature.txt"),
        git=None,
    )
    result = run.run()
    assert result.status == "complete"
    assert result.iterations == 2
    log = subprocess.run(
        ["git", "log", "--format=%s"], cwd=root,
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    # init plus one kept experiment; the second scores no better than main
    # (no margin), so it is discarded and stays on its own branch.
    assert len(log) == 2
    notes = (root / ".clk" / "state" / "overnight" / "e2e" / "notes.md").read_text(encoding="utf-8")
    assert notes.count("## iter") == 2
    assert load_end_state(paths, "e2e")["status"] == "complete"
