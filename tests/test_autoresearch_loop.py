"""Unit tests for clk_harness.orchestration.autoresearch_loop.

Pin the existing behaviour of ``Experiment`` and ``AutoresearchLoop.run``
with fake runner/evaluator objects and ``tmp_path`` folders: no provider,
network, model or git call. The real git helpers are monkeypatched only
where a test drives the evaluator gate.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

from clk_harness.config import Paths
from clk_harness.orchestration import autoresearch_loop
from clk_harness.orchestration.autoresearch_loop import AutoresearchLoop, Experiment

SURVEY = "Q: Which cache key is stale after a config reload?"
ANALYST = "Finding: the cache key is rebuilt from the wrong config field."
CRITIC = "The finding holds up; the repro is enough."


@dataclass
class FakeResponse:
    text: str = ""
    ok: bool = True


@dataclass
class FakeRun:
    response: FakeResponse
    files_written: List[str] = field(default_factory=list)


@dataclass
class FakeResult:
    ok: bool
    summary_text: str = ""

    def summary(self) -> str:
        return self.summary_text


class FakeRunner:
    """AgentRunner stand-in: one response per agent, every dispatch recorded."""

    def __init__(
        self,
        responses: Dict[str, str],
        observer: Any = None,
        clk_cfg: Dict[str, Any] = None,
        on_run: Any = None,
    ) -> None:
        self.responses = responses
        self.observer = observer
        self.clk_cfg = clk_cfg or {}
        self.on_run = on_run
        self.calls: List[Dict[str, Any]] = []

    def run(self, agent_name: str, objective: str, *, extra: Dict[str, Any] = None, dry_run: bool = None) -> FakeRun:
        self.calls.append({"agent": agent_name, "objective": objective, "extra": extra, "dry_run": dry_run})
        if self.on_run is not None:
            self.on_run(self, agent_name)
        return FakeRun(FakeResponse(text=self.responses.get(agent_name, "")))


class FakeEvaluator:
    def __init__(self, ok: bool = True, summary_text: str = "PASS") -> None:
        self.ok = ok
        self.summary_text = summary_text
        self.calls = 0

    def run(self) -> FakeResult:
        self.calls += 1
        return FakeResult(ok=self.ok, summary_text=self.summary_text)


class RecordingObserver:
    def __init__(self) -> None:
        self.lines: List[str] = []

    def log(self, line: str) -> None:
        self.lines.append(line)


class RaisingObserver:
    def __init__(self) -> None:
        self.attempts = 0

    def log(self, line: str) -> None:
        self.attempts += 1
        raise RuntimeError("observer exploded")


def _loop(
    tmp_path: Path, runner: FakeRunner, evaluator: FakeEvaluator | None = None, max_iterations: int = 1
) -> AutoresearchLoop:
    # Slice 4 gives each step its own experiment branch, which needs a repository.
    from clk_harness.git_ops import init_repo

    if not (tmp_path / ".git").exists():
        init_repo(tmp_path)
        # A worktree branch needs something to branch from.
        subprocess.run(
            ["git", "-c", "user.email=t@e", "-c", "user.name=t",
             "commit", "--allow-empty", "-qm", "base"],
            cwd=tmp_path, check=True,
        )
    return AutoresearchLoop(Paths(tmp_path), runner, evaluator or FakeEvaluator(), max_iterations=max_iterations)


def test_experiment_fields_and_record_shape() -> None:
    exp = Experiment(index=1, started_at="t0", finished_at="t1", question="Q", finding="F", committed=False)
    assert exp.index == 1
    assert exp.committed is False
    # _record jsonl-serialises __dict__, so the key set is the wire shape. Slice 4
    # added the scoring fields; they default to a zeroed, reasonless run.
    assert exp.__dict__ == {
        "index": 1,
        "started_at": "t0",
        "finished_at": "t1",
        "question": "Q",
        "finding": "F",
        "committed": False,
        "score": 0.0,
        "main_score": 0.0,
        "reason": "",
        "branch": None,
        "signals": None,
        "outcome": "",
        "regressions": "not checked",
    }


def test_run_stops_after_max_iterations(tmp_path: Path) -> None:
    runner = FakeRunner({"ralph": SURVEY, "analyst": ANALYST, "critic": CRITIC})
    exps = _loop(tmp_path, runner, max_iterations=3).run(dry_run=True)
    assert [e.index for e in exps] == [1, 2, 3]
    assert [c["agent"] for c in runner.calls] == ["ralph", "analyst", "critic"] * 3
    assert all(e.committed is False for e in exps)


def test_run_stops_early_when_done_md_exists(tmp_path: Path) -> None:
    paths = Paths(tmp_path)

    def stop_after_first(runner: FakeRunner, agent: str) -> None:
        if agent == "ralph":
            paths.state.mkdir(parents=True, exist_ok=True)
            (paths.state / "done.md").write_text("done\n", encoding="utf-8")

    runner = FakeRunner({"ralph": SURVEY, "analyst": ANALYST, "critic": CRITIC}, on_run=stop_after_first)
    exps = _loop(tmp_path, runner, max_iterations=5).run(dry_run=True)
    assert [e.index for e in exps] == [1]
    assert [c["agent"] for c in runner.calls] == ["ralph", "analyst", "critic"]


def test_dry_run_flags_every_dispatch_and_skips_the_evaluator(tmp_path: Path, monkeypatch) -> None:
    # A dry run never touches git: an add_all call would be a bug.
    monkeypatch.setattr(
        autoresearch_loop, "add_all", lambda root: (_ for _ in ()).throw(AssertionError("git in dry_run"))
    )
    runner = FakeRunner({"ralph": SURVEY, "analyst": ANALYST, "critic": CRITIC})
    evaluator = FakeEvaluator()
    exps = _loop(tmp_path, runner, evaluator, max_iterations=2).run(dry_run=True)
    assert len(exps) == 2
    assert all(c["dry_run"] is True for c in runner.calls)
    assert evaluator.calls == 0


def test_record_writes_one_json_line_per_experiment(tmp_path: Path) -> None:
    runner = FakeRunner({"ralph": SURVEY, "analyst": ANALYST, "critic": CRITIC})
    exps = _loop(tmp_path, runner, max_iterations=2).run(dry_run=True)
    lines = (Paths(tmp_path).state / "experiments.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    # The scoring slice added a signals field; compare the wire shape minus it.
    rec0 = dict(exps[0].__dict__)
    rec0.pop('signals', None)
    rec1 = dict(exps[1].__dict__)
    rec1.pop('signals', None)
    line0 = json.loads(lines[0])
    line0.pop('signals', None)
    line1 = json.loads(lines[1])
    line1.pop('signals', None)
    assert line0 == rec0
    assert line1 == rec1
    first = json.loads(lines[0])
    assert first["index"] == 1
    assert first["question"] == SURVEY
    assert first["finding"] == ANALYST[:400]
    assert first["committed"] is False


def test_observer_log_tolerates_an_observer_that_raises(tmp_path: Path) -> None:
    observer = RaisingObserver()
    runner = FakeRunner({"ralph": SURVEY, "analyst": ANALYST, "critic": CRITIC}, observer=observer)
    exps = _loop(tmp_path, runner).run(dry_run=True)
    assert len(exps) == 1
    assert observer.attempts > 0

    recording = RecordingObserver()
    runner = FakeRunner({"ralph": SURVEY, "analyst": ANALYST, "critic": CRITIC}, observer=recording)
    _loop(tmp_path, runner).run(dry_run=True)
    assert any("autoresearch #1 :: survey" in line for line in recording.lines)
    assert any("analyst" in line for line in recording.lines)
    assert any("critic" in line for line in recording.lines)


def test_evaluator_pass_commits_the_step(tmp_path: Path, monkeypatch) -> None:
    committed: Dict[str, Any] = {}
    monkeypatch.setattr(autoresearch_loop, "add_all", lambda root: True)

    def fake_commit(root: Path, **kwargs: Any) -> bool:
        committed.update(kwargs)
        return True

    monkeypatch.setattr(autoresearch_loop, "git_commit", fake_commit)
    runner = FakeRunner({"ralph": SURVEY, "analyst": ANALYST, "critic": CRITIC})
    exps = _loop(tmp_path, runner, FakeEvaluator(ok=True)).run()
    assert exps[0].committed is True
    assert committed["agent"] == "autoresearch"
    assert committed["files_changed"] == []
    assert "eval=PASS" in committed["validation"]


def test_a_failed_step_is_discarded_and_its_branch_kept(tmp_path: Path, monkeypatch) -> None:
    """Slice 4: a failed experiment is discarded with its branch, never hard-reset."""
    monkeypatch.setattr(autoresearch_loop, "add_all", lambda root: True)
    runner = FakeRunner({"ralph": SURVEY, "analyst": ANALYST, "critic": CRITIC})
    exps = _loop(tmp_path, runner, FakeEvaluator(ok=False, summary_text="FAIL tests")).run()
    assert exps[0].committed is False
    from clk_harness.experiments import ExperimentsAPI

    api = ExperimentsAPI(tmp_path)
    assert [r["outcome"] for r in api.history()] == ["discard"]
    # The branch survives for reference rather than being reset away.
    branches = subprocess.run(
        ["git", "branch", "--list", "exp/*"], cwd=str(tmp_path),
        capture_output=True, text=True,
    ).stdout.strip()
    assert branches, "the experiment branch was removed"
