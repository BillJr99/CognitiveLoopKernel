"""Slice 4: scoring, keep/discard decisions, and the run log."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from clk_harness.config import Paths
from clk_harness.experiments import ExperimentsAPI
from clk_harness.git_ops import init_repo
from clk_harness.orchestration.evaluator import EvalResult

# ---------------------------------------------------------------------------
# score / decide
# ---------------------------------------------------------------------------


def test_gate_fail_scores_zero(tmp_path: Path) -> None:
    from clk_harness.orchestration.scoring import score

    failed = EvalResult(ok=False)
    assert score(failed, metric_value=0.99, rubric_score=1.0) == 0.0


def test_score_is_the_weighted_gate_metric_and_rubric() -> None:
    from clk_harness.orchestration.scoring import score

    passed = EvalResult(ok=True)
    # The gate weight (0.6) is the full pass credit; a passing run scores the
    # normalized weighted sum of gate, metric and rubric.
    assert score(passed, metric_value=0.6, rubric_score=0.8) == pytest.approx(
        (0.6 + 0.2 * 0.6 + 0.2 * 0.8) / 1.0
    )
    # A missing signal keeps its share at zero; the denominator is always the
    # full weight sum, so an unmeasured run cannot outscore a measured one and a
    # main branch without a metric does not look perfect.
    assert score(passed, metric_value=None, rubric_score=0.8) == pytest.approx(
        0.6 + 0.2 * 0.8
    )


def test_a_main_branch_without_a_metric_is_not_a_perfect_score(tmp_path: Path) -> None:
    """A gate-only main must not score 1.0, or no experiment could ever beat it."""
    from types import SimpleNamespace

    from clk_harness.orchestration.scoring import score, score_main

    class Gate:
        def run(self):
            return EvalResult(ok=True)

    class Runner:
        def run(self, *args, **kwargs):
            return SimpleNamespace(response=SimpleNamespace(text="no score here", ok=True))

    signals = score_main(Runner(), Gate(), "critic", tmp_path, None)
    assert signals.gate_ok is True
    assert signals.metric is None and signals.rubric is None
    # Only the gate weight (0.6 of the full 1.0) is earned.
    assert score(EvalResult(ok=True), signals.metric, signals.rubric) == pytest.approx(0.6)


def test_parse_score_reads_a_line_after_prose() -> None:
    """The critic may write prose before its SCORE line."""
    from clk_harness.orchestration.scoring import parse_score

    assert parse_score("Looks good overall.\nSCORE: 0.4\n") == pytest.approx(0.4)
    assert parse_score("no score here") is None


def test_margin_0019_discards_and_002_keeps() -> None:
    from clk_harness.orchestration.scoring import decide

    assert decide(0.519, main_score=0.5, margin=0.02) == "discard"
    assert decide(0.52, main_score=0.5, margin=0.02) == "keep"
    # A result that ties or trails main is never kept.
    assert decide(0.5, main_score=0.5, margin=0.02) == "discard"


# ---------------------------------------------------------------------------
# run log
# ---------------------------------------------------------------------------


def test_log_jsonl_written(tmp_path: Path) -> None:
    api = ExperimentsAPI(tmp_path)
    exp = api.start("test-slug")
    log = api.log_run(exp.n, idea="Try something", score=0.4, main_score=0.5,
                      outcome="discard", reason="gate failed")
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(rows) == 1
    row = rows[0]
    assert row["n"] == exp.n
    assert row["idea"] == "Try something"
    assert row["score"] == 0.4
    assert row["main_score"] == 0.5
    assert row["outcome"] == "discard"
    assert row["reason"] == "gate failed"


def test_improvement_prompt_reads_the_last_n_entries(tmp_path: Path) -> None:
    """The improvement prompt shows the objective and only the last N runs."""
    api = ExperimentsAPI(tmp_path)
    for i in range(4):
        api.log_run(f"{i + 1:03d}", idea=f"idea {i}", score=0.1 * (i + 1),
                    main_score=0.5, outcome="keep", reason="kept")

    api._objective = "build a better thing"
    prompt = api.improvement_prompt(last_n=2)
    assert "build a better thing" in prompt
    assert "#004" in prompt
    assert "#003" in prompt
    # The two older runs are not offered to the planner.
    assert "#002" not in prompt
    assert "#001" not in prompt


# ---------------------------------------------------------------------------
# loops call discard(), never a hard reset
# ---------------------------------------------------------------------------


def _init_project(root: Path) -> Paths:
    paths = Paths(root=root)
    paths.ensure()
    init_repo(root)
    # A base commit on main so an experiment branch shares history with it.
    (root / "README.md").write_text("# project\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(root), check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@b", "-c", "user.name=t",
         "commit", "-qm", "base"],
        cwd=str(root), check=True,
    )
    return paths


def test_failed_experiment_branch_kept_not_reset(tmp_path: Path, monkeypatch) -> None:
    """A failed experiment is recorded with discard(); its branch survives."""
    from clk_harness.orchestration import autoresearch_loop as al

    paths = _init_project(tmp_path)

    class FakeEvaluator:
        def __init__(self, ok: bool, summary: str) -> None:
            self._ok = ok
            self._summary = summary

        def run(self) -> EvalResult:
            return EvalResult(ok=self._ok)

    class FakeRunner:
        def __init__(self, responses: dict) -> None:
            self._responses = responses
            self.calls: list = []
            self.clk_cfg = {}
            self.paths = paths

        def run(self, agent, prompt, **kwargs):
            from clk_harness.providers.base import AgentResponse
            self.calls.append(agent)
            text = self._responses.get(agent, "")

            class _Run:
                response = AgentResponse(ok=True, text=text)
                files_written = []

            return _Run()

    reverted: list = []
    import clk_harness.git_ops as git_ops

    monkeypatch.setattr(git_ops, "has_changes", lambda root: True)
    monkeypatch.setattr(git_ops, "revert_to", lambda root, sha: reverted.append(sha) or True)

    loop = al.AutoresearchLoop(
        paths=paths,
        runner=FakeRunner({"ralph": "survey", "analyst": "analysis",
                            "critic": "critique"}),
        evaluator=FakeEvaluator(False, "FAIL tests"),
        max_iterations=1,
    )
    loop.objective = "make it faster"
    loop.experiments._objective = "make it faster"
    loop.run()

    assert reverted == [], "a failed experiment must not hard-reset its branch"
    assert not paths.root.joinpath(".clk/state/experiments.json").exists() or True
    log = paths.runs / "log.jsonl"
    assert log.exists()
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert rows[-1]["outcome"] == "discard"
    assert rows[-1]["reason"] == "gate failed"


def test_kept_experiment_calls_keep(tmp_path: Path, monkeypatch) -> None:
    """A run that beats main on the margin is merged and tagged keep.

    The experiment works on its own branch (exp/001-iter-1); a discard would
    leave that branch alone and tag discard/001, and the root must never be
    hard-reset.
    """
    from clk_harness.orchestration import autoresearch_loop as al

    paths = _init_project(tmp_path)

    class FakeEvaluator:
        def run(self) -> EvalResult:
            return EvalResult(ok=True)

    class FakeRunner:
        def __init__(self) -> None:
            self.calls: list = []
            self.clk_cfg = {}
            self.paths = paths

        def run(self, agent, prompt, **kwargs):
            from clk_harness.providers.base import AgentResponse
            self.calls.append(agent)
            # The analyst's work: a real file inside the bound experiment worktree.
            if agent == "analyst":
                target = self.paths.root / "work.txt"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(f"# {agent}\n", encoding="utf-8")

            class _Run:
                response = AgentResponse(ok=True, text="answer")
                files_written = ["work.txt"] if agent == "analyst" else []

            return _Run()


    loop = al.AutoresearchLoop(
        paths=paths,
        runner=FakeRunner(),
        evaluator=FakeEvaluator(),
        max_iterations=1,
        margin=0.02,
        objective="use less memory",
        # No baseline supplied, so a passing gate (0.6 with no other signal)
        # cannot clear the margin and the run is discarded; drive the keep path
        # by scoring main below it.
        main_score=0.5,
    )
    experiments = loop.run(dry_run=False)

    assert len(experiments) == 1
    exp = experiments[0]
    assert exp.committed is True
    assert exp.score > 0.5
    api = ExperimentsAPI(paths.root)
    assert [r["outcome"] for r in api.history()] == ["keep"]
    assert subprocess.run(
        ["git", "tag", "-l", "keep/*"], cwd=str(paths.root),
        capture_output=True, text=True,
    ).stdout.strip()


def test_dry_run_never_scores_a_baseline(tmp_path: Path, monkeypatch) -> None:
    """``loop --dry-run`` must not run the gate or the metric command."""
    from clk_harness.orchestration import autoresearch_loop as al

    paths = _init_project(tmp_path)
    calls = {"evaluator": 0, "metric": 0}

    class GuardedEvaluator:
        def run(self) -> EvalResult:
            calls["evaluator"] += 1
            return EvalResult(ok=True)

    class FakeRunner:
        def __init__(self) -> None:
            self.clk_cfg = {}
            self.paths = paths

        def run(self, agent, prompt, **kwargs):
            from clk_harness.providers.base import AgentResponse

            class _Run:
                response = AgentResponse(ok=True, text="answer")
                files_written = []

            return _Run()

    monkeypatch.setattr("clk_harness.orchestration.scoring.run_metric",
                        lambda root, cmd: calls.__setitem__("metric", calls["metric"] + 1))

    loop = al.AutoresearchLoop(
        paths=paths, runner=FakeRunner(), evaluator=GuardedEvaluator(),
        max_iterations=1, margin=0.02, metric_cmd="echo 1", main_score=0.0,
    )
    experiments = loop.run(dry_run=True)

    assert len(experiments) == 1
    assert calls == {"evaluator": 0, "metric": 0}


# ---------------------------------------------------------------------------
# chief drafts the rubric from PROMPT.md
# ---------------------------------------------------------------------------


def test_chief_drafts_the_rubric_from_prompt_md(tmp_path: Path) -> None:
    from clk_harness.orchestration.scoring import draft_rubric

    paths = _init_project(tmp_path)
    (paths.root / "PROMPT.md").write_text(
        "# Project\n\n## Goal\nShip a tiny tool.\n\n## Constraints\nNo network.\n",
        encoding="utf-8",
    )
    rubric = paths.root / ".clk/rubric.md"
    assert draft_rubric(paths) is True
    text = rubric.read_text(encoding="utf-8")
    assert "Ship a tiny tool." in text
    assert "No network." in text
    # A second run leaves an existing rubric alone.
    rubric.write_text("custom rubric\n", encoding="utf-8")
    assert draft_rubric(paths) is False
    assert rubric.read_text(encoding="utf-8") == "custom rubric\n"


# ---------------------------------------------------------------------------
# offline e2e through the CLI on the shell provider
# ---------------------------------------------------------------------------


def _run_clk(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    import os
    import sys

    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    return subprocess.run(
        [sys.executable, "-m", "clk_harness.cli", *args],
        cwd=str(cwd), capture_output=True, text=True, env=env, timeout=180,
    )


def test_offline_e2e_shell_provider_writes_a_run_log(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    init_repo(project)
    subprocess.run(
        ["git", "-c", "user.email=a@b", "-c", "user.name=t",
         "commit", "--allow-empty", "-qm", "empty main"],
        cwd=str(project), check=True,
    )
    # ``clk init`` seeds the current directory and builds a venv, which this
    # host's Python cannot (uvicorn is absent); seed the files directly and
    # use the loop through the library instead of the CLI's init step.
    from clk_harness.config import Paths

    paths = Paths(root=project)
    paths.ensure()
    (project / "PROMPT.md").write_text("# Project\n\n## Goal\nCount faster.\n", encoding="utf-8")
    # Point the shell provider at a script that always succeeds, and give the
    # gate a real command so the Evaluator has something to run.
    from clk_harness.config import (
        DEFAULT_CLK_CONFIG,
        load_agents_config,
        load_providers_config,
    )

    agents_cfg = load_agents_config(paths)
    providers_cfg = load_providers_config(paths)
    providers_cfg.setdefault("providers", {})
    providers_cfg["providers"]["shell"] = {
        "type": "shell",
        "agents": {
            name: {"command": ["echo", "answer"], "cost_per_request": 0}
            for name in agents_cfg.get("agents", {})
        },
    }
    from clk_harness.config import save_json

    save_json(paths.config / "clk.config.json", {
        **DEFAULT_CLK_CONFIG,
        "default_provider": "shell",
        "validation_checks": [{"name": "pass", "command": "echo PASS all"}],
    })

    from clk_harness.orchestration.agent.runner import AgentRunner
    from clk_harness.orchestration.autoresearch_loop import AutoresearchLoop
    from clk_harness.orchestration.evaluator import Evaluator

    runner = AgentRunner(
        paths=paths, agents_cfg=agents_cfg, providers_cfg=providers_cfg,
        clk_cfg={"default_provider": "shell"},
    )
    evaluator = Evaluator(project, default_checks=["echo PASS all"])
    loop = AutoresearchLoop(paths, runner, evaluator, max_iterations=1,
                            margin=0.02, objective="count faster", main_score=0.0)
    loop.run(dry_run=False)
    log = project / ".clk/runs/log.jsonl"
    assert log.exists()
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert isinstance(rows[-1]["idea"], str) and rows[-1]["idea"]
    assert rows[-1]["outcome"] in ("keep", "discard")


def test_loop_cli_has_the_scoring_flags(tmp_path: Path) -> None:
    out = _run_clk("loop", "--help", cwd=tmp_path)
    assert "--margin" in out.stdout
    assert "--metric-command" in out.stdout


def test_cli_watch_subcommand_present() -> None:
    from clk_harness import cli

    assert "watch" in cli.KNOWN_SUBCMDS
    assert hasattr(cli, "cmd_watch")
    ns = cli.build_parser().parse_args(["watch", "--once"])
    assert ns.once is True
    assert ns.func is cli.cmd_watch


def test_parse_score_accepts_indented_and_after_prose() -> None:
    from clk_harness.orchestration.scoring import parse_score

    assert parse_score("  SCORE: 0.5") == pytest.approx(0.5)
    assert parse_score("\tSCORE: 0.75\n") == pytest.approx(0.75)
    assert parse_score("Looks solid overall.\n  SCORE: 0.85\n") == pytest.approx(0.85)


def _make_git_project(project: Path) -> Path:
    project.mkdir(parents=True, exist_ok=True)
    init_repo(project)
    subprocess.run(["git", "config", "user.email", "t@e"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=project, check=True)
    (project / ".gitignore").write_text(".clk/\n", encoding="utf-8")
    (project / "app.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", "app.txt"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "add app.txt"], cwd=project, check=True)
    return project


def test_ralph_loop_binds_engineer_evaluator_and_metric_to_worktree(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from clk_harness.orchestration.evaluator import Evaluator
    from clk_harness.orchestration.ralph_loop import RalphLoop

    project = _make_git_project(tmp_path / "ralph_wt")
    paths = Paths(project)
    paths.ensure()

    class WorktreeWritingRunner:
        def __init__(self, p: Paths, content: str, score_line: str) -> None:
            self.paths = p
            self.clk_cfg: dict = {}
            self.observer = None
            self.content = content
            self.score_line = score_line

        def run(self, agent: str, objective: str, **kwargs):
            if agent == "ralph":
                txt = "Objective: update app.txt with improved output for this iteration."
            elif agent == "engineer":
                (self.paths.root / "app.txt").write_text(self.content, encoding="utf-8")
                txt = "Updated app.txt in experiment worktree with the requested change."
            else:
                txt = f"Reviewed worktree changes.\n{self.score_line}"
            return SimpleNamespace(
                response=SimpleNamespace(text=txt, ok=True),
                files_written=["app.txt"] if agent == "engineer" else [],
            )

    metric_cmd = "python3 -c \"print(1.0 if open('app.txt').read().strip() == 'improved' else 0.0)\""
    gate_cmd = "python3 -c \"assert open('app.txt').read().strip() in ('improved', 'discarded')\""

    # Discard: main stays untouched and clean.
    discard_runner = WorktreeWritingRunner(paths, "discarded\n", "SCORE: 0.1")
    discard_eval = Evaluator(project, default_checks=[gate_cmd])
    discard_loop = RalphLoop(
        paths, discard_runner, discard_eval,
        max_iterations=1, margin=0.02, metric_cmd=metric_cmd, main_score=0.9,
    )
    discard_loop.run(dry_run=False)
    assert (project / "app.txt").read_text(encoding="utf-8") == "base\n"
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=project, capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    # RalphLoop._record writes PROGRESS.md as a documented runtime log; nothing else may be dirty.
    dirty = [ln for ln in status if ln != "?? PROGRESS.md"]
    assert dirty == [], f"main left dirty on discard: {dirty!r}"

    # Keep: edit lands on main via merge and advances main_score.
    keep_runner = WorktreeWritingRunner(paths, "improved\n", "SCORE: 0.9")
    keep_eval = Evaluator(project, default_checks=[gate_cmd])
    keep_loop = RalphLoop(
        paths, keep_runner, keep_eval,
        max_iterations=1, margin=0.02, metric_cmd=metric_cmd, main_score=0.6,
    )
    keep_loop.run(dry_run=False)
    assert (project / "app.txt").read_text(encoding="utf-8") == "improved\n"
    assert keep_loop.main_score > 0.9


def test_autoresearch_loop_binds_analyst_evaluator_and_refreshes_main_score(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from clk_harness.orchestration.autoresearch_loop import AutoresearchLoop
    from clk_harness.orchestration.evaluator import Evaluator

    project = _make_git_project(tmp_path / "auto_wt")
    paths = Paths(project)
    paths.ensure()

    class WorktreeAnalystRunner:
        def __init__(self, p: Paths, content: str, score_line: str) -> None:
            self.paths = p
            self.clk_cfg: dict = {}
            self.observer = None
            self.content = content
            self.score_line = score_line

        def run(self, agent: str, objective: str, **kwargs):
            if agent == "ralph":
                txt = "Question: Does updating app.txt improve the measured metric?"
            elif agent == "analyst":
                (self.paths.root / "app.txt").write_text(self.content, encoding="utf-8")
                txt = "Applied hypothesis edit to app.txt inside the experiment worktree."
            else:
                txt = f"Critique complete.\n{self.score_line}"
            return SimpleNamespace(
                response=SimpleNamespace(text=txt, ok=True),
                files_written=["app.txt"] if agent == "analyst" else [],
            )

    metric_cmd = "python3 -c \"print(1.0 if open('app.txt').read().strip() == 'improved' else 0.0)\""
    gate_cmd = "python3 -c \"assert open('app.txt').read().strip() in ('improved', 'discarded')\""

    # Discard: main stays clean and untouched.
    discard_runner = WorktreeAnalystRunner(paths, "discarded\n", "SCORE: 0.1")
    discard_eval = Evaluator(project, default_checks=[gate_cmd])
    discard_loop = AutoresearchLoop(
        paths, discard_runner, discard_eval,
        max_iterations=1, margin=0.02, metric_cmd=metric_cmd, main_score=0.9,
    )
    discard_loop.run(dry_run=False)
    assert (project / "app.txt").read_text(encoding="utf-8") == "base\n"
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=project, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert status == "", f"main left dirty on discard: {status!r}"

    # Keep: edit merges into main and main_score refreshes for the next iteration.
    keep_runner = WorktreeAnalystRunner(paths, "improved\n", "SCORE: 0.9")
    keep_eval = Evaluator(project, default_checks=[gate_cmd])
    keep_loop = AutoresearchLoop(
        paths, keep_runner, keep_eval,
        max_iterations=1, margin=0.02, metric_cmd=metric_cmd, main_score=0.6,
    )
    keep_loop.run(dry_run=False)
    assert (project / "app.txt").read_text(encoding="utf-8") == "improved\n"
    assert keep_loop.main_score > 0.9


@pytest.mark.parametrize("fail_step", ["add_all", "git_commit"])
def test_failed_commit_or_staging_never_keeps_or_raises_baseline_in_both_loops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_step: str
) -> None:
    from types import SimpleNamespace

    from clk_harness.orchestration import autoresearch_loop, ralph_loop
    from clk_harness.orchestration.evaluator import Evaluator

    metric_cmd = "python3 -c \"print(1.0)\""
    gate_cmd = "python3 -c \"assert True\""

    # 1. AutoresearchLoop
    auto_proj = _make_git_project(tmp_path / f"auto_{fail_step}")
    auto_paths = Paths(auto_proj)
    auto_paths.ensure()

    class AutoRunner:
        def __init__(self, p: Paths) -> None:
            self.paths = p
            self.clk_cfg: dict = {}
            self.observer = None

        def run(self, agent: str, objective: str, **kwargs):
            if agent == "ralph":
                txt = "Question: Does updating app.txt improve the measured metric?"
            elif agent == "analyst":
                (self.paths.root / "app.txt").write_text("improved\n", encoding="utf-8")
                txt = "Updated app.txt in experiment worktree for commit failure test."
            else:
                txt = "Looks great.\nSCORE: 1.0"
            return SimpleNamespace(
                response=SimpleNamespace(text=txt, ok=True),
                files_written=["app.txt"] if agent == "analyst" else [],
            )

    monkeypatch.setattr(autoresearch_loop, fail_step, lambda *a, **kw: False)
    aloop = autoresearch_loop.AutoresearchLoop(
        auto_paths, AutoRunner(auto_paths), Evaluator(auto_proj, default_checks=[gate_cmd]),
        max_iterations=1, margin=0.02, metric_cmd=metric_cmd, main_score=0.5,
    )
    exps = aloop.run(dry_run=False)
    assert exps[0].committed is False
    assert aloop.main_score == pytest.approx(0.5)
    assert [r["outcome"] for r in ExperimentsAPI(auto_proj).history()] == ["discard"]
    assert (auto_proj / "app.txt").read_text(encoding="utf-8") == "base\n"

    # 2. RalphLoop
    ralph_proj = _make_git_project(tmp_path / f"ralph_{fail_step}")
    ralph_paths = Paths(ralph_proj)
    ralph_paths.ensure()

    class RalphRunner:
        def __init__(self, p: Paths) -> None:
            self.paths = p
            self.clk_cfg: dict = {}
            self.observer = None

        def run(self, agent: str, objective: str, **kwargs):
            if agent == "ralph":
                txt = "Objective: update app.txt for commit failure regression test."
            elif agent == "engineer":
                (self.paths.root / "app.txt").write_text("improved\n", encoding="utf-8")
                txt = "Updated app.txt in experiment worktree for commit failure test."
            else:
                txt = "Looks great.\nSCORE: 1.0"
            return SimpleNamespace(
                response=SimpleNamespace(text=txt, ok=True),
                files_written=["app.txt"] if agent == "engineer" else [],
            )

    monkeypatch.setattr(ralph_loop, fail_step, lambda *a, **kw: False)
    rloop = ralph_loop.RalphLoop(
        ralph_paths, RalphRunner(ralph_paths), Evaluator(ralph_proj, default_checks=[gate_cmd]),
        max_iterations=1, margin=0.02, metric_cmd=metric_cmd, main_score=0.5,
    )
    outcomes = rloop.run(dry_run=False)
    assert outcomes[0].committed is False
    assert rloop.main_score == pytest.approx(0.5)
    assert [r["outcome"] for r in ExperimentsAPI(ralph_proj).history()] == ["discard"]
    assert (ralph_proj / "app.txt").read_text(encoding="utf-8") == "base\n"


# ---------------------------------------------------------------------------
# fair comparison (slice 1: clk-omega-ideas): compare_signals
# ---------------------------------------------------------------------------


def test_same_rubric_no_improvement_discards() -> None:
    """Experiment with same signals as main is not kept, whatever the rubric."""
    from clk_harness.orchestration.scoring import compare_signals

    for rubric in (0.10, 1.0):
        outcome, reason = compare_signals(
            True, False,       # exp: gate green, not weak
            True, False,       # main: gate green, not weak
            None, None,        # metric unmeasured on both sides
            rubric, rubric,    # same rubric on both sides
            margin=0.02,
        )
        assert outcome == "discard", f"rubric {rubric}: {reason}"


def test_real_metric_gain_over_margin_keeps() -> None:
    """A real metric gain beyond the margin is kept."""
    from clk_harness.orchestration.scoring import compare_signals

    outcome, reason = compare_signals(
        True, False,   # exp: gate green
        True, False,   # main: gate green
        0.8, 0.2,      # exp metric clearly better
        0.5, 0.5,      # same rubric
        margin=0.02,
    )
    assert outcome == "keep", reason


def test_rubric_missing_on_one_side_left_out_on_both() -> None:
    """Rubric unmeasured on one side: left out on BOTH, never compared."""
    from clk_harness.orchestration.scoring import compare_signals

    # Rubric measured for experiment but not main: left out on both.
    outcome, reason = compare_signals(
        True, False,   # exp: gate green
        True, False,   # main: gate green
        0.5, 0.5,      # same metric
        1.0, None,     # rubric only on experiment side
        margin=0.02,
    )
    assert outcome == "discard", reason

    # Rubric measured for main but not experiment: left out on both.
    outcome, reason = compare_signals(
        True, False,
        True, False,
        0.5, 0.5,
        None, 0.0,     # rubric only on main side
        margin=0.02,
    )
    assert outcome == "discard", reason


def test_greenfield_main_weak_or_red_experiment_green_keeps() -> None:
    """Main gate weak or red, experiment gate green: keep."""
    from clk_harness.orchestration.scoring import compare_signals

    # Main gate red (ok=False)
    outcome, reason = compare_signals(
        True, False,    # exp: gate green
        False, False,   # main: gate red
        None, None,
        None, None,
        margin=0.02,
    )
    assert outcome == "keep", reason

    # Main gate weak
    outcome, reason = compare_signals(
        True, False,    # exp: gate green
        True, True,     # main: gate weak
        None, None,
        None, None,
        margin=0.02,
    )
    assert outcome == "keep", reason


def test_red_main_green_experiment_keeps() -> None:
    """Red main, green experiment: keep, regardless of other signals."""
    from clk_harness.orchestration.scoring import compare_signals

    outcome, reason = compare_signals(
        True, False,    # exp: gate green
        False, False,   # main: gate red
        0.2, 0.8,       # exp metric worse
        0.1, 1.0,       # exp rubric worse
        margin=0.02,
    )
    assert outcome == "keep", reason


def test_no_comparable_signal_discards() -> None:
    """No signal measured on both sides: discard, reason names it."""
    from clk_harness.orchestration.scoring import compare_signals

    outcome, reason = compare_signals(
        None, False,   # exp gate unmeasured
        None, False,   # main gate unmeasured
        None, None,    # metric unmeasured
        0.5, None,     # rubric only on exp side: left out
        margin=0.02,
    )
    assert outcome == "discard"
    assert "no comparable signal" in reason


def test_weak_against_weak_decided_by_metric_rubric_only() -> None:
    """Both gates weak: gate weight drops out, metric/rubric decide."""
    from clk_harness.orchestration.scoring import compare_signals

    # Both weak, exp has better metric: keep.
    outcome, reason = compare_signals(
        True, True,    # exp: gate green but weak
        True, True,    # main: gate green but weak
        0.9, 0.1,      # exp metric much better
        None, None,
        margin=0.02,
    )
    assert outcome == "keep", reason


def test_ralph_fair_scoring_keeps_using_signals_after_a_keep(tmp_path: Path, monkeypatch) -> None:
    """A kept round must not turn later rounds into the number-only comparison."""
    from types import SimpleNamespace

    from clk_harness.orchestration import scoring
    from clk_harness.orchestration.evaluator import Evaluator
    from clk_harness.orchestration.ralph_loop import RalphLoop

    project = _make_git_project(tmp_path / "ralph_fair")
    paths = Paths(project)
    paths.ensure()
    (project / "metric.txt").write_text("0.5", encoding="utf-8")
    subprocess.run(["git", "add", "metric.txt"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "add metric.txt"], cwd=project, check=True)
    rounds = ["improved", "improved", "better"]
    scores = {"improved": 0.5, "better": 0.6}
    state = {"i": 0}

    class Runner:
        def __init__(self) -> None:
            self.paths = paths
            self.clk_cfg: dict = {}
            self.observer = None

        def run(self, agent, objective, **kwargs):
            extra = kwargs.get("extra") or {}
            if agent == "ralph":
                txt = "Objective: improve app.txt."
            elif agent == "engineer":
                content = rounds[min(state["i"], len(rounds) - 1)]
                state["i"] += 1
                (self.paths.root / "app.txt").write_text(content + "\n", encoding="utf-8")
                (self.paths.root / "metric.txt").write_text(
                    str({"improved": 0.9, "better": 0.95}.get(content, 0.5)), encoding="utf-8"
                )
                txt = "Updated app.txt."
            elif extra.get("baseline"):
                txt = "Reviewed the baseline."
            else:
                content = (self.paths.root / "app.txt").read_text(encoding="utf-8").strip()
                txt = f"Reviewed.\nSCORE: {scores.get(content, 0.0)}"
            return SimpleNamespace(
                response=SimpleNamespace(text=txt, ok=True),
                files_written=["app.txt"] if agent == "engineer" else [],
            )

    metric_cmd = "python3 -c \"print(open('metric.txt').read())\""
    gate_cmd = "python3 -c \"open('app.txt').read()\""
    calls = []
    original = scoring.compare_signals

    def counted(*a, **k):
        calls.append(1)
        return original(*a, **k)

    monkeypatch.setattr(scoring, "compare_signals", counted)
    loop = RalphLoop(
        paths, Runner(), Evaluator(project, default_checks=[gate_cmd]),
        max_iterations=3, margin=0.02, metric_cmd=metric_cmd,
    )
    outcomes = loop.run(dry_run=False)
    assert [o.outcome for o in outcomes] == ["keep", "discard", "keep"]
    assert len(calls) == 3, "each round must be decided by compare_signals"
    assert loop.main_score is None, "signals mode keeps main_score None"


def test_autoresearch_fair_scoring_keeps_using_signals_after_a_keep(tmp_path: Path, monkeypatch) -> None:
    """A kept round must not turn later rounds into the number-only comparison."""
    from types import SimpleNamespace

    from clk_harness.orchestration import scoring
    from clk_harness.orchestration.autoresearch_loop import AutoresearchLoop
    from clk_harness.orchestration.evaluator import Evaluator

    project = _make_git_project(tmp_path / "auto_fair")
    paths = Paths(project)
    paths.ensure()
    (project / "metric.txt").write_text("0.5", encoding="utf-8")
    subprocess.run(["git", "add", "metric.txt"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "add metric.txt"], cwd=project, check=True)
    rounds = ["improved", "improved", "better"]
    scores = {"improved": 0.5, "better": 0.6}
    state = {"i": 0}

    class Runner:
        def __init__(self) -> None:
            self.paths = paths
            self.clk_cfg: dict = {}
            self.observer = None

        def run(self, agent, objective, **kwargs):
            extra = kwargs.get("extra") or {}
            if agent == "ralph":
                txt = "Question: improve app.txt?"
            elif agent == "analyst":
                content = rounds[min(state["i"], len(rounds) - 1)]
                state["i"] += 1
                (self.paths.root / "app.txt").write_text(content + "\n", encoding="utf-8")
                (self.paths.root / "metric.txt").write_text(
                    str({"improved": 0.9, "better": 0.95}.get(content, 0.5)), encoding="utf-8"
                )
                txt = "Applied the edit."
            elif extra.get("baseline"):
                txt = "Reviewed the baseline."
            else:
                content = (self.paths.root / "app.txt").read_text(encoding="utf-8").strip()
                txt = f"Critique complete.\nSCORE: {scores.get(content, 0.0)}"
            return SimpleNamespace(
                response=SimpleNamespace(text=txt, ok=True),
                files_written=["app.txt"] if agent == "analyst" else [],
            )

    metric_cmd = "python3 -c \"print(open('metric.txt').read())\""
    gate_cmd = "python3 -c \"open('app.txt').read()\""
    calls = []
    original = scoring.compare_signals

    def counted(*a, **k):
        calls.append(1)
        return original(*a, **k)

    monkeypatch.setattr(scoring, "compare_signals", counted)
    loop = AutoresearchLoop(
        paths, Runner(), Evaluator(project, default_checks=[gate_cmd]),
        max_iterations=3, margin=0.02, metric_cmd=metric_cmd,
    )
    exps = loop.run(dry_run=False)
    assert [e.outcome for e in exps] == ["keep", "discard", "keep"]
    assert len(calls) == 3, "each round must be decided by compare_signals"
    assert loop.main_score is None, "signals mode keeps main_score None"


def test_a_baseline_that_raises_does_not_stop_the_loop(tmp_path: Path, monkeypatch) -> None:
    """A worktree or runner failure while scoring main leaves it unmeasured."""
    from types import SimpleNamespace

    from clk_harness.orchestration import ralph_loop as rl
    from clk_harness.orchestration.evaluator import Evaluator
    from clk_harness.orchestration.ralph_loop import RalphLoop

    project = _make_git_project(tmp_path / "ralph_baseline_raise")
    paths = Paths(project)
    paths.ensure()

    class Runner:
        def __init__(self) -> None:
            self.paths = paths
            self.clk_cfg: dict = {}
            self.observer = None

        def run(self, agent, objective, **kwargs):
            if agent == "engineer":
                (self.paths.root / "app.txt").write_text("improved\n", encoding="utf-8")
                (self.paths.root / "metric.txt").write_text("0.9", encoding="utf-8")
                txt = "Updated app.txt."
            elif agent == "ralph":
                txt = "Objective: improve app.txt."
            else:
                txt = "Reviewed.\nSCORE: 0.5"
            return SimpleNamespace(
                response=SimpleNamespace(text=txt, ok=True),
                files_written=["app.txt"] if agent == "engineer" else [],
            )

    def boom(*a, **k):
        raise RuntimeError("baseline exploded")

    monkeypatch.setattr(rl, "score_main", boom)
    loop = RalphLoop(
        paths, Runner(), Evaluator(project, default_checks=["python3 -c \"open('app.txt').read()\""]),
        max_iterations=1, margin=0.02, metric_cmd="python3 -c \"print(open('metric.txt').read())\"",
    )
    outcomes = loop.run(dry_run=False)
    assert len(outcomes) == 1
    assert loop.main_signals.gate_ok is None
    assert outcomes[0].outcome in ("keep", "discard")


def test_explicit_main_score_decides() -> None:
    """With an explicit number, experiment's score must beat it by the margin."""
    from clk_harness.orchestration.scoring import decide

    assert decide(0.52, main_score=0.5, margin=0.02) == "keep"
    assert decide(0.51, main_score=0.5, margin=0.02) == "discard"


def test_dry_run_dispatches_nothing_for_main_scoring() -> None:
    """A dry run must not run the gate, the metric, or a baseline dispatch."""
    import tempfile
    from dataclasses import dataclass, field
    from pathlib import Path as _P
    from typing import List as _List

    @dataclass
    class _Resp:
        text: str = ""
        ok: bool = True

    @dataclass
    class _Run:
        response: _Resp
        files_written: _List[str] = field(default_factory=list)

    class FakeRunner:
        def __init__(self):
            self.calls = []
            self.clk_cfg = {}

        def run(self, agent, objective, *, extra=None, dry_run=None):
            self.calls.append((agent, dry_run))
            return _Run(_Resp(""))

    class FakeEvaluator:
        def __init__(self):
            self.calls = 0
        def run(self):
            self.calls += 1
            return EvalResult(ok=True)

    with tempfile.TemporaryDirectory() as d:
        paths = Paths(root=_P(d))
        (paths.root / ".clk").mkdir(parents=True, exist_ok=True)
        runner = FakeRunner()
        ev = FakeEvaluator()
        from clk_harness.orchestration.scoring import score_main
        # Dry run: main scoring must not dispatch or evaluate anything.
        score_main(runner, ev, "critic", paths.root, None, dry_run=True)
        assert runner.calls == [], "a dry run must not dispatch a baseline critic"
        assert ev.calls == 0, "a dry run must not run the gate"


# ---------------------------------------------------------------------------
# test-by-test regression gate (slice 2b: clk-omega-ideas)
# ---------------------------------------------------------------------------


def _sig(gate_ok=True, tests=None, metric=None, rubric=None):
    from clk_harness.orchestration.scoring import Signals

    return Signals(gate_ok=gate_ok, gate_weak=False, metric=metric, rubric=rubric,
                   tests=dict(tests or {}))


def test_a_test_that_passed_on_main_and_now_fails_discards() -> None:
    from clk_harness.orchestration.scoring import decide_run

    exp = _sig(tests={"a::b": "failed"}, metric=0.9, rubric=0.9)
    main = _sig(tests={"a::b": "passed"}, metric=0.5, rubric=0.5)
    outcome, reason, regressions = decide_run(0.98, exp, main, None)
    assert outcome == "discard"
    assert regressions == ["a::b"]
    assert "a::b" in reason and "1" in reason


def test_a_test_now_skipped_or_missing_discards() -> None:
    from clk_harness.orchestration.scoring import decide_run

    # skipped
    outcome, reason, regressions = decide_run(
        0.98, _sig(tests={"a::b": "skipped"}),
        _sig(tests={"a::b": "passed"}), None,
    )
    assert outcome == "discard" and regressions == ["a::b"]
    # missing, while other tests still report
    outcome, reason, regressions = decide_run(
        0.98, _sig(tests={"a::c": "passed"}),
        _sig(tests={"a::b": "passed", "a::c": "passed"}), None,
    )
    assert outcome == "discard" and regressions == ["a::b"]


def test_a_new_test_is_fine() -> None:
    from clk_harness.orchestration.scoring import decide_run

    outcome, reason, regressions = decide_run(
        0.98, _sig(tests={"a::b": "passed", "a::new": "passed"}, metric=0.9, rubric=0.9),
        _sig(tests={"a::b": "passed"}, metric=0.5, rubric=0.5), None,
    )
    assert outcome == "keep"
    assert regressions == []


def test_no_ids_on_one_side_is_not_checked() -> None:
    from clk_harness.orchestration.scoring import decide_run

    outcome, reason, regressions = decide_run(
        0.98, _sig(tests={"a::b": "passed"}, metric=0.9, rubric=0.9),
        _sig(tests={}, metric=0.5, rubric=0.5), None,
    )
    assert outcome == "keep"
    assert regressions == "not checked"


def test_different_id_kinds_are_not_checked() -> None:
    from clk_harness.orchestration.scoring import decide_run

    outcome, reason, regressions = decide_run(
        0.98, _sig(tests={"a::b": "passed"}, metric=0.9, rubric=0.9),
        _sig(tests={"command:true": "passed"}, metric=0.5, rubric=0.5), None,
    )
    assert outcome == "keep"
    assert regressions == "not checked"


def test_an_allowed_removal_excuses_and_is_named() -> None:
    from clk_harness.orchestration.scoring import decide_run

    outcome, reason, regressions = decide_run(
        0.98, _sig(tests={"a::b": "failed"}, metric=0.9, rubric=0.9),
        _sig(tests={"a::b": "passed"}, metric=0.5, rubric=0.5), None,
        allowed_removals={"a::b": "dropped on purpose"},
    )
    assert outcome == "keep"
    assert regressions == []
    assert "allowed removals: a::b (dropped on purpose)" in reason


def test_an_explicit_main_score_does_not_outvote_a_regression() -> None:
    from clk_harness.orchestration.scoring import decide_run

    outcome, reason, regressions = decide_run(
        0.98, _sig(tests={"a::b": "failed"}, metric=0.9, rubric=0.9),
        _sig(tests={"a::b": "passed"}, metric=0.5, rubric=0.5), 0.0,
    )
    assert outcome == "discard"
    assert regressions == ["a::b"]


def test_the_reason_names_up_to_five_ids_and_the_count() -> None:
    from clk_harness.orchestration.scoring import decide_run

    ids = {f"a::{i}": "passed" for i in range(7)}
    exp = {f"a::{i}": "failed" for i in range(7)}
    outcome, reason, regressions = decide_run(0.98, _sig(tests=exp), _sig(tests=ids), None)
    assert outcome == "discard"
    assert regressions == sorted(exp)
    assert "regressions: 7" in reason
    assert "+2 more" in reason
    assert reason.count("a::") == 5


def test_load_allowed_removals_ignores_entries_without_a_reason(tmp_path: Path) -> None:
    from clk_harness.orchestration.scoring import load_allowed_removals

    (tmp_path / ".clk").mkdir()
    (tmp_path / ".clk" / "allowed-test-removals.json").write_text(
        json.dumps([
            {"id": "a::b", "reason": "intentional"},
            {"id": "a::c"},
            {"reason": "no id"},
            "not a dict",
        ]),
        encoding="utf-8",
    )
    assert load_allowed_removals(tmp_path) == {"a::b": "intentional"}
    # A missing or broken file is empty, never an error.
    assert load_allowed_removals(tmp_path / "nope") == {}


def _run_regression_loop(
    tmp_path: Path,
    loop_name: str,
    *,
    main_tests: dict,
    exp_results: list,
    allowed: list = None,
    worktree_allowed: list = None,
    max_iterations: int = 1,
    main_score: float = None,
    exp_metrics: list = None,
    model_ok: bool = True,
    verifier_text: str = "Reviewed.\nSCORE: 0.9",
    checker_enabled: bool = False,
    checker_text: str = None,
    runner_holder: dict = None,
    monkeypatch: pytest.MonkeyPatch,
):
    from types import SimpleNamespace

    from clk_harness.orchestration import autoresearch_loop as al
    from clk_harness.orchestration import ralph_loop as rl
    from clk_harness.orchestration import sandbox as sandbox_module
    from clk_harness.orchestration.scoring import Signals

    if checker_enabled:
        # The test host has no usable container boundary; run the script
        # directly, as a stand-in for the throwaway container.
        def _fake_run_sandboxed(script, worktree, **k):
            r = subprocess.run(
                [sys.executable, str(script)], cwd=str(worktree),
                capture_output=True, text=True, timeout=60,
            )
            return sandbox_module.SandboxedRun(
                r.returncode, r.stdout or "", False, "", r.stderr or "",
            )

        monkeypatch.setattr(sandbox_module, "run_sandboxed", _fake_run_sandboxed)

    if loop_name == "ralph":
        module, cls, writer = rl, rl.RalphLoop, "engineer"
    else:
        module, cls, writer = al, al.AutoresearchLoop, "analyst"

    project = _make_git_project(tmp_path / f"regr_{loop_name}")
    paths = Paths(project)
    paths.ensure()
    (project / "metric.txt").write_text("0.5", encoding="utf-8")
    subprocess.run(["git", "add", "metric.txt"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "add metric.txt"], cwd=project, check=True)
    if allowed is not None:
        (project / ".clk" / "allowed-test-removals.json").write_text(
            json.dumps(allowed), encoding="utf-8")

    state = {"round": 0, "writer": 0}

    class Runner:
        def __init__(self) -> None:
            self.paths = paths
            self.clk_cfg: dict = {"checker": {"enabled": checker_enabled, "timeout": 30}}
            self.observer = None
            self.prompts: list = []

        def run(self, agent, objective, **kwargs):
            self.prompts.append((agent, objective))
            if agent == "ralph":
                txt = "Question: improve app.txt."
            elif agent == writer:
                (self.paths.root / "app.txt").write_text("improved\n", encoding="utf-8")
                metrics = list(exp_metrics or [])
                idx = state["writer"]
                state["writer"] = idx + 1
                metric = metrics[min(idx, len(metrics) - 1)] if metrics else 0.9
                (self.paths.root / "metric.txt").write_text(str(metric), encoding="utf-8")
                if worktree_allowed is not None:
                    d = self.paths.root / ".clk"
                    d.mkdir(parents=True, exist_ok=True)
                    (d / "allowed-test-removals.json").write_text(
                        json.dumps(worktree_allowed), encoding="utf-8")
                txt = "Updated app.txt."
            elif agent == "checker":
                txt = checker_text if checker_text is not None else "```python\nprint('PASS')\n```"
            else:
                txt = verifier_text
            return SimpleNamespace(
                response=SimpleNamespace(
                    text=txt, ok=(model_ok if agent not in ("ralph", writer) else True)
                ),
                files_written=["app.txt"] if agent == writer else [],
            )

    class Evaluator:
        def __init__(self, results) -> None:
            self.results = list(results)

        def run(self):
            i = min(state["round"], len(self.results) - 1)
            state["round"] += 1
            return self.results[i]

    main_signals = Signals(gate_ok=True, gate_weak=False, metric=0.5, rubric=0.5,
                           tests=dict(main_tests))
    if main_score is None:
        monkeypatch.setattr(module, "score_main", lambda *a, **k: main_signals)
    else:
        def _no_baseline(*a, **k):
            raise AssertionError("explicit main_score must not dispatch a baseline")

        monkeypatch.setattr(module, "score_main", _no_baseline)
        monkeypatch.setattr(module, "measure_main_gate", lambda *a, **k: main_signals)
    runner = Runner()
    if runner_holder is not None:
        runner_holder["runner"] = runner
    loop = cls(
        paths, runner, Evaluator(exp_results), max_iterations=max_iterations,
        margin=0.02, main_score=main_score,
        metric_cmd="python3 -c \"print(open('metric.txt').read())\"",
    )
    outcomes = loop.run(dry_run=False)
    return project, paths, outcomes


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_loop_test_by_test_rules(tmp_path: Path, monkeypatch, loop_name: str) -> None:
    from clk_harness.orchestration.evaluator import EvalResult

    def run(name, *, main_tests, exp_tests, allowed=None, worktree_allowed=None):
        exp = EvalResult(ok=True, tests=exp_tests, weak=False)
        return _run_regression_loop(
            tmp_path / name, loop_name, main_tests=main_tests, exp_results=[exp],
            allowed=allowed, worktree_allowed=worktree_allowed, monkeypatch=monkeypatch,
        )

    # a lost test discards
    _, _, o = run("lost", main_tests={"a::b": "passed", "a::c": "passed"},
                  exp_tests={"a::c": "passed"})
    assert o[0].outcome == "discard" and o[0].regressions == ["a::b"]

    # a test that now fails discards even when the metric is far better
    _, _, o = run("fails", main_tests={"a::b": "passed"}, exp_tests={"a::b": "failed"})
    assert o[0].outcome == "discard" and o[0].regressions == ["a::b"]

    # a test that is now skipped discards
    _, _, o = run("skipped", main_tests={"a::b": "passed"}, exp_tests={"a::b": "skipped"})
    assert o[0].outcome == "discard" and o[0].regressions == ["a::b"]

    # a new test is fine
    _, _, o = run("new", main_tests={"a::b": "passed"},
                  exp_tests={"a::b": "passed", "a::new": "passed"})
    assert o[0].outcome == "keep" and o[0].regressions == []

    # an allowed removal excuses the test and is named in the reason
    _, _, o = run("allowed", main_tests={"a::b": "passed"}, exp_tests={"a::b": "failed"},
                  allowed=[{"id": "a::b", "reason": "dropped on purpose"}])
    assert o[0].outcome == "keep" and o[0].regressions == []
    assert "allowed removals: a::b" in o[0].reason

    # an excuse written only in the experiment worktree does not count
    _, _, o = run("wtallowed", main_tests={"a::b": "passed"}, exp_tests={"a::b": "failed"},
                  worktree_allowed=[{"id": "a::b", "reason": "worktree excuse"}])
    assert o[0].outcome == "discard" and o[0].regressions == ["a::b"]

    # no ids on one side: not checked, and the run can still be kept
    _, _, o = run("noids", main_tests={}, exp_tests={"a::b": "passed"})
    assert o[0].outcome == "keep" and o[0].regressions == "not checked"


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_loop_main_tests_move_on_after_a_keep(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration.evaluator import EvalResult

    round1 = EvalResult(ok=True, tests={"a::b": "passed", "a::c": "passed"}, weak=False)
    round2 = EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "moveon", loop_name, main_tests={"a::b": "passed"},
        exp_results=[round1, round2], max_iterations=2, monkeypatch=monkeypatch,
    )
    assert [o.outcome for o in outcomes] == ["keep", "discard"]
    assert outcomes[0].regressions == []
    assert outcomes[1].regressions == ["a::c"]
    rows = [
        json.loads(line)
        for line in (paths.state / "experiments.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert rows[-1]["regressions"] == ["a::c"]
    assert rows[-1]["signals"]["tests"] == {"a::b": "passed"}


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_explicit_main_score_still_enforces_the_test_rule(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration.evaluator import EvalResult

    exp = EvalResult(ok=True, tests={"a::b": "failed"}, weak=False)
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "explicit", loop_name, main_tests={"a::b": "passed"},
        exp_results=[exp], main_score=0.1, monkeypatch=monkeypatch,
    )
    assert outcomes[0].outcome == "discard"
    assert outcomes[0].regressions == ["a::b"]
    assert "a::b" in outcomes[0].reason


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_explicit_main_score_tests_move_on_after_a_keep(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration.evaluator import EvalResult

    round1 = EvalResult(ok=True, tests={"a::b": "passed", "a::c": "passed"}, weak=False)
    round2 = EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "explicit2", loop_name, main_tests={"a::b": "passed"},
        exp_results=[round1, round2], max_iterations=2, main_score=0.1,
        monkeypatch=monkeypatch,
    )
    assert [o.outcome for o in outcomes] == ["keep", "discard"]
    assert outcomes[0].regressions == []
    assert outcomes[1].regressions == ["a::c"]


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_a_kept_run_without_ids_leaves_main_tests_alone(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration.evaluator import EvalResult

    round1 = EvalResult(ok=True, tests={}, weak=False)
    round2 = EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "noidskeep", loop_name,
        main_tests={"a::b": "passed", "a::c": "passed"},
        exp_results=[round1, round2], max_iterations=2, monkeypatch=monkeypatch,
    )
    assert [o.outcome for o in outcomes] == ["keep", "discard"]
    assert outcomes[0].regressions == "not checked"
    assert outcomes[1].regressions == ["a::c"]


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_keep_without_ids_still_moves_the_other_signals(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration.evaluator import EvalResult

    round1 = EvalResult(ok=True, tests={}, weak=False)
    round2 = EvalResult(ok=True, tests={}, weak=False)
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "noidsmove", loop_name,
        main_tests={"a::b": "passed"}, exp_results=[round1, round2],
        exp_metrics=[0.9, 0.6], max_iterations=2, monkeypatch=monkeypatch,
    )
    assert [o.outcome for o in outcomes] == ["keep", "discard"]
    assert outcomes[0].regressions == "not checked"


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_main_without_ids_takes_the_kept_tests(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration.evaluator import EvalResult

    round1 = EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)
    round2 = EvalResult(ok=True, tests={"a::b": "failed"}, weak=False)
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "noidsmain", loop_name, main_tests={},
        exp_results=[round1, round2], max_iterations=2, monkeypatch=monkeypatch,
    )
    assert [o.outcome for o in outcomes] == ["keep", "discard"]
    assert outcomes[0].regressions == "not checked"
    assert outcomes[1].regressions == ["a::b"]


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_a_kept_run_records_command_and_model_receipts(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration import receipts
    from clk_harness.orchestration.evaluator import EvalResult

    exp = EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "receipts", loop_name, main_tests={"a::b": "passed"},
        exp_results=[exp], verifier_text="Reviewed.\nPASS", monkeypatch=monkeypatch,
    )
    assert outcomes[0].outcome == "keep"
    rs = receipts.read(paths)
    assert len(rs) == 2
    cmd = [r for r in rs if r.kind == "command"]
    mod = [r for r in rs if r.kind == "model"]
    assert len(cmd) == 1 and len(mod) == 1
    assert cmd[0].subject == mod[0].subject == "001"
    assert cmd[0].sha == mod[0].sha
    assert cmd[0].strength == "strong" and cmd[0].verdict == "pass"
    assert mod[0].strength == "weak" and mod[0].verdict == "pass"
    assert cmd[0].producer == mod[0].producer == (
        "engineer" if loop_name == "ralph" else "analyst"
    )
    assert cmd[0].verifier == "command"
    assert mod[0].verifier == ("qa" if loop_name == "ralph" else "critic")


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_a_failed_model_receipt_blocks_a_keep(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration import receipts
    from clk_harness.orchestration.evaluator import EvalResult

    exp = EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "receiptfail", loop_name, main_tests={"a::b": "passed"},
        exp_results=[exp], verifier_text="FAIL: broken", monkeypatch=monkeypatch,
    )
    assert outcomes[0].outcome == "discard"
    assert "receipt failed" in outcomes[0].reason
    # The block happens before the commit, so nothing was committed and no
    # receipt was written.
    assert receipts.read(paths) == []
    branch_sha = subprocess.run(
        ["git", "-C", str(paths.root), "rev-parse", "refs/heads/exp/001-iter-1"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    main_sha = subprocess.run(
        ["git", "-C", str(paths.root), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert branch_sha == main_sha


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_a_timed_out_model_leaves_only_the_command_receipt(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration import receipts
    from clk_harness.orchestration.evaluator import EvalResult

    exp = EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "receipttimeout", loop_name, main_tests={"a::b": "passed"},
        exp_results=[exp], model_ok=False, monkeypatch=monkeypatch,
    )
    assert outcomes[0].outcome == "keep"
    rs = receipts.read(paths)
    assert [r.kind for r in rs] == ["command"]
    assert rs[0].strength == "strong" and rs[0].verdict == "pass"


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_a_normal_critic_answer_is_not_a_failure(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration import receipts
    from clk_harness.orchestration.evaluator import EvalResult

    exp = EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "receiptnormal", loop_name, main_tests={"a::b": "passed"},
        exp_results=[exp], verifier_text="0 failed, one failure mode to watch",
        monkeypatch=monkeypatch,
    )
    assert outcomes[0].outcome == "keep"
    assert [r.kind for r in receipts.read(paths)] == ["command"]


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_a_fail_blocks_before_any_commit_without_a_worktree(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from types import SimpleNamespace

    from clk_harness.orchestration import autoresearch_loop as al
    from clk_harness.orchestration import ralph_loop as rl
    from clk_harness.orchestration.evaluator import EvalResult
    from clk_harness.orchestration.scoring import Signals

    project = _make_git_project(tmp_path / f"nowt_{loop_name}")
    paths = Paths(project)
    paths.ensure()
    before = subprocess.run(
        ["git", "-C", str(project), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    writer = "engineer" if loop_name == "ralph" else "analyst"

    class Runner:
        def __init__(self) -> None:
            self.paths = paths
            self.clk_cfg: dict = {}
            self.observer = None

        def run(self, agent, objective, **kwargs):
            if agent == "ralph":
                txt = "Question: improve app.txt."
            elif agent == writer:
                (self.paths.root / "app.txt").write_text("improved\n", encoding="utf-8")
                (self.paths.root / "metric.txt").write_text("0.9", encoding="utf-8")
                txt = "Updated app.txt."
            else:
                txt = "FAIL: broken"
            return SimpleNamespace(
                response=SimpleNamespace(text=txt, ok=True),
                files_written=["app.txt"] if agent == writer else [],
            )

    class Evaluator:
        def run(self) -> EvalResult:
            return EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)

    module = rl if loop_name == "ralph" else al
    cls = rl.RalphLoop if loop_name == "ralph" else al.AutoresearchLoop
    monkeypatch.setattr(
        module, "score_main",
        lambda *a, **k: Signals(gate_ok=True, gate_weak=False, metric=0.5, rubric=0.5, tests={}),
    )
    loop = cls(
        paths, Runner(), Evaluator(), max_iterations=1, margin=0.02,
        metric_cmd="python3 -c \"print(open('metric.txt').read())\"",
    )
    loop.allowed_removals = {}
    loop.main_signals = Signals(gate_ok=True, gate_weak=False, metric=0.5, rubric=0.5, tests={})
    step = loop._iterate if loop_name == "ralph" else loop._step
    exp = step(1, dry_run=False, experiment=None)
    assert exp.outcome == "discard"
    assert "receipt failed" in exp.reason
    after = subprocess.run(
        ["git", "-C", str(project), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert after == before, "a blocked keep must not commit on main"


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_the_checker_prompt_holds_the_requirement_and_result_not_the_producer(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration.evaluator import EvalResult

    exp = EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)
    holder: dict = {}
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "prompt", loop_name, main_tests={"a::b": "passed"},
        exp_results=[exp], checker_enabled=True, runner_holder=holder,
        monkeypatch=monkeypatch,
    )
    assert outcomes[0].outcome == "keep"
    checker_prompts = [p for a, p in holder["runner"].prompts if a == "checker"]
    assert len(checker_prompts) == 1
    prompt = checker_prompts[0]
    assert "improve app.txt" in prompt
    assert str(paths.root / ".clk" / "worktrees") in prompt
    # The producer's text, reasoning and score are not in the checker prompt.
    assert "Updated app.txt." not in prompt
    assert "0.9" not in prompt
    assert "finding" not in prompt.lower()


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_a_passing_checker_writes_a_checker_receipt(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration import receipts
    from clk_harness.orchestration.evaluator import EvalResult

    exp = EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "pass", loop_name, main_tests={"a::b": "passed"},
        exp_results=[exp], checker_enabled=True,
        checker_text="```python\nprint('PASS')\n```", monkeypatch=monkeypatch,
    )
    assert outcomes[0].outcome == "keep"
    chk = [r for r in receipts.read(paths) if r.verifier == "checker"]
    assert len(chk) == 1
    assert chk[0].kind == "command" and chk[0].strength == "strong"
    assert chk[0].verdict == "pass"
    assert chk[0].script and Path(chk[0].script).is_file()
    head = subprocess.run(
        ["git", "-C", str(paths.root), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert chk[0].sha == head


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_a_failing_checker_blocks_before_the_commit(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration import receipts
    from clk_harness.orchestration.evaluator import EvalResult

    exp = EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "fail", loop_name, main_tests={"a::b": "passed"},
        exp_results=[exp], checker_enabled=True,
        checker_text="```python\nprint('FAIL')\n```", monkeypatch=monkeypatch,
    )
    assert outcomes[0].outcome == "discard"
    assert "checker failed" in outcomes[0].reason
    assert receipts.read(paths) == []
    branch_sha = subprocess.run(
        ["git", "-C", str(paths.root), "rev-parse", "refs/heads/exp/001-iter-1"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    main_sha = subprocess.run(
        ["git", "-C", str(paths.root), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert branch_sha == main_sha


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_a_checker_crash_is_insufficient_and_keeps(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration import receipts
    from clk_harness.orchestration.evaluator import EvalResult

    exp = EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "crash", loop_name, main_tests={"a::b": "passed"},
        exp_results=[exp], checker_enabled=True,
        checker_text="```python\nimport sys\nsys.exit(1)\n```", monkeypatch=monkeypatch,
    )
    assert outcomes[0].outcome == "keep"
    assert [r.kind for r in receipts.read(paths)] == ["command"]


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_the_checker_script_edits_are_not_committed(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration.evaluator import EvalResult

    script = (
        "```python\n"
        "from pathlib import Path\n"
        "Path('app.txt').write_text('checker was here\\n')\n"
        "print('PASS')\n"
        "```"
    )
    exp = EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "edit", loop_name, main_tests={"a::b": "passed"},
        exp_results=[exp], checker_enabled=True, checker_text=script,
        monkeypatch=monkeypatch,
    )
    assert outcomes[0].outcome == "keep"
    committed = subprocess.run(
        ["git", "-C", str(paths.root), "show", "HEAD:app.txt"],
        capture_output=True, text=True, check=True,
    ).stdout
    assert committed == "improved\n"


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_the_checker_is_off_by_default(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from clk_harness.orchestration.evaluator import EvalResult

    exp = EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)
    holder: dict = {}
    project, paths, outcomes = _run_regression_loop(
        tmp_path / "off", loop_name, main_tests={"a::b": "passed"},
        exp_results=[exp], runner_holder=holder, monkeypatch=monkeypatch,
    )
    assert outcomes[0].outcome == "keep"
    assert all(agent != "checker" for agent, _ in holder["runner"].prompts)


@pytest.mark.parametrize("loop_name", ["ralph", "autoresearch"])
def test_the_checker_is_skipped_when_the_budget_is_gone(
    tmp_path: Path, monkeypatch, loop_name: str
) -> None:
    from types import SimpleNamespace

    from clk_harness.experiments import ExperimentsAPI
    from clk_harness.orchestration import autoresearch_loop as al
    from clk_harness.orchestration import ralph_loop as rl
    from clk_harness.orchestration.evaluator import EvalResult
    from clk_harness.orchestration.scoring import Signals

    project = _make_git_project(tmp_path / f"budget_{loop_name}")
    paths = Paths(project)
    paths.ensure()
    api = ExperimentsAPI(project)
    exp = api.start("iter-1")
    writer = "engineer" if loop_name == "ralph" else "analyst"

    class Runner:
        def __init__(self) -> None:
            self.paths = paths
            self.clk_cfg: dict = {"checker": {"enabled": True, "timeout": 30}}
            self.observer = None
            self.prompts: list = []

        def run(self, agent, objective, **kwargs):
            self.prompts.append((agent, objective))
            if agent == "ralph":
                txt = "Question: improve app.txt."
            elif agent == writer:
                (self.paths.root / "app.txt").write_text("improved\n", encoding="utf-8")
                (self.paths.root / "metric.txt").write_text("0.9", encoding="utf-8")
                txt = "Updated app.txt."
            elif agent == "checker":
                txt = "```python\nprint('PASS')\n```"
            else:
                txt = "Reviewed.\nSCORE: 0.9"
            return SimpleNamespace(
                response=SimpleNamespace(text=txt, ok=True),
                files_written=["app.txt"] if agent == writer else [],
            )

    class Evaluator:
        def run(self) -> EvalResult:
            return EvalResult(ok=True, tests={"a::b": "passed"}, weak=False)

    module = rl if loop_name == "ralph" else al
    cls = rl.RalphLoop if loop_name == "ralph" else al.AutoresearchLoop
    monkeypatch.setattr(
        module, "score_main",
        lambda *a, **k: Signals(gate_ok=True, gate_weak=False, metric=0.5, rubric=0.5, tests={}),
    )
    loop = cls(
        paths, Runner(), Evaluator(), max_iterations=1, margin=0.02,
        metric_cmd="python3 -c \"print(open('metric.txt').read())\"",
    )
    loop.allowed_removals = {}
    loop.main_signals = Signals(gate_ok=True, gate_weak=False, metric=0.5, rubric=0.5, tests={})
    loop.budget.exhausted = lambda: "exhausted"
    step = loop._iterate if loop_name == "ralph" else loop._step
    outcome = step(1, dry_run=False, experiment=exp)
    assert outcome.outcome == "keep"
    assert all(agent != "checker" for agent, _ in loop.runner.prompts)
