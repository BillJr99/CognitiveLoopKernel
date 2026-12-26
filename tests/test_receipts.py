"""Slice 3: receipts for kept results (clk-omega-ideas)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from clk_harness.config import Paths
from clk_harness.orchestration import receipts
from clk_harness.orchestration.receipts import Receipt


def _paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


def _receipt(**over) -> Receipt:
    base = dict(
        subject="001",
        sha="abc123",
        producer="analyst",
        verifier="critic",
        kind="model",
        strength="weak",
        verdict="pass",
        time="2026-12-26T00:00:00",
    )
    base.update(over)
    return Receipt(**base)


def _raw(paths: Paths):
    f = Path(paths.runs) / "receipts.jsonl"
    if not f.is_file():
        return []
    return [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]


def _git_repo(tmp_path: Path) -> Path:
    from clk_harness.git_ops import init_repo

    root = tmp_path / "repo"
    root.mkdir()
    init_repo(root)
    subprocess.run(["git", "config", "user.email", "t@e"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)
    (root / "app.py").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)
    return root


def _commit(root: Path, msg: str, text: str = "x=1\n") -> str:
    (root / "app.py").write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", msg], cwd=root, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _head(root: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _log_keep(paths: Paths, n: str) -> None:
    """Write the run-log row the loop writes before it keeps."""
    runs = Path(paths.runs)
    runs.mkdir(parents=True, exist_ok=True)
    with (runs / "log.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"n": n, "idea": "x", "score": 0.9, "main_score": 0.0,
                             "outcome": "keep", "reason": "good",
                             "timestamp": "2026-12-26T00:00:00"}) + "\n")


# --- one test per receipt field -------------------------------------------


def test_receipt_subject_field(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    receipts.record(paths, _receipt(subject="007"))
    assert receipts.read(paths)[0].subject == "007"
    assert _raw(paths)[0]["subject"] == "007"


def test_receipt_sha_field(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    receipts.record(paths, _receipt(sha="deadbeef"))
    assert receipts.read(paths)[0].sha == "deadbeef"
    assert _raw(paths)[0]["sha"] == "deadbeef"


def test_receipt_producer_field(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    receipts.record(paths, _receipt(producer="engineer"))
    assert receipts.read(paths)[0].producer == "engineer"
    assert _raw(paths)[0]["producer"] == "engineer"


def test_receipt_verifier_field(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    receipts.record(paths, _receipt(verifier="qa"))
    assert receipts.read(paths)[0].verifier == "qa"
    assert _raw(paths)[0]["verifier"] == "qa"


def test_receipt_kind_field(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    receipts.record(paths, _receipt(kind="command"))
    assert receipts.read(paths)[0].kind == "command"
    assert _raw(paths)[0]["kind"] == "command"


def test_receipt_strength_field(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    receipts.record(paths, _receipt(strength="strong"))
    assert receipts.read(paths)[0].strength == "strong"
    assert _raw(paths)[0]["strength"] == "strong"


def test_receipt_verdict_field(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    receipts.record(paths, _receipt(verdict="fail"))
    assert receipts.read(paths)[0].verdict == "fail"
    assert _raw(paths)[0]["verdict"] == "fail"


def test_receipt_time_field(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    receipts.record(paths, _receipt(time="2026-12-26T01:02:03"))
    assert receipts.read(paths)[0].time == "2026-12-26T01:02:03"
    assert _raw(paths)[0]["time"] == "2026-12-26T01:02:03"


# --- verdict parsing -------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("PASS", "pass"),
        ("**PASS** all good, 0 failed", "pass"),
        ("Verdict: FAIL\nlogin broken", "fail"),
        ("12 passed, 0 failed", None),
        ("The failure mode is X", None),
        ("Failure modes considered", None),
        ("PASS / FAIL with reasons", None),
        ("## Result: PASS\nno failures", "pass"),
        ("PASS\nFAIL: login", "fail"),
        ("- FAILED: build", "fail"),
        ("Tests pass.", None),
        ("Fail rate 0%", None),
    ],
)
def test_parse_verdict_table(text, expected) -> None:
    assert receipts.parse_verdict(text) == expected


# --- the rules -------------------------------------------------------------


def test_a_receipt_for_another_sha_does_not_count(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    receipts.record(paths, _receipt(sha="abc123"))
    assert receipts.has_verification(paths, "abc123") is True
    assert receipts.has_verification(paths, "other") is False
    assert receipts.for_sha(paths, "other") == []


def test_the_producers_own_pass_does_not_count(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    receipts.record(paths, _receipt(producer="analyst", verifier="analyst"))
    assert receipts.has_verification(paths, "abc123") is False
    assert receipts.for_subject(paths, "001") == []


def test_has_verification_needs_a_pass_and_no_fail(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    receipts.record(paths, _receipt(verifier="critic", verdict="fail"))
    assert receipts.has_verification(paths, "abc123") is False
    receipts.record(paths, _receipt(
        sha="def456", verifier="command", kind="command", strength="strong", verdict="pass"
    ))
    assert receipts.has_verification(paths, "def456") is True
    receipts.record(paths, _receipt(sha="def456", verifier="qa", verdict="fail"))
    assert receipts.has_verification(paths, "def456") is False


def test_passes_do_not_outvote(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    receipts.record(paths, _receipt(verifier="command", kind="command", strength="strong", verdict="pass"))
    receipts.record(paths, _receipt(verifier="qa", verdict="pass"))
    receipts.record(paths, _receipt(verifier="critic", verdict="fail"))
    assert receipts.has_verification(paths, "abc123") is False


def test_record_keep_writes_a_command_and_a_model_receipt(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    rs = receipts.record_keep(
        paths, "001", "abc123", producer="analyst", verifier="critic",
        gate_ok=True, model_verdict="pass", when="2026-12-26T00:00:00",
    )
    assert [r.kind for r in rs] == ["command", "model"]
    assert [r.strength for r in rs] == ["strong", "weak"]
    assert all(r.subject == "001" and r.sha == "abc123" for r in rs)
    assert all(r.producer == "analyst" for r in rs)
    assert [r.verifier for r in rs] == ["command", "critic"]
    assert receipts.has_verification(paths, "abc123") is True


def test_record_keep_without_a_verdict_writes_only_the_command(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    rs = receipts.record_keep(
        paths, "001", "abc123", producer="analyst", verifier="critic",
        gate_ok=True, model_verdict=None, when="2026-12-26T00:00:00",
    )
    assert [r.kind for r in rs] == ["command"]
    assert receipts.has_verification(paths, "abc123") is True


# --- done_gate uses the HEAD receipt, with the old rule as fallback --------


def test_a_receipt_for_head_satisfies_the_ralph_pass(tmp_path: Path) -> None:
    from clk_harness.orchestration.done_gate import has_ralph_pass

    root = _git_repo(tmp_path)
    paths = Paths(root=root)
    paths.ensure()
    sha = _head(root)
    assert has_ralph_pass(paths) is False  # no receipts file yet
    _log_keep(paths, "001")
    receipts.record(paths, _receipt(sha=sha))
    assert has_ralph_pass(paths) is True


def test_a_receipt_for_another_sha_does_not_satisfy_the_ralph_pass(tmp_path: Path) -> None:
    from clk_harness.orchestration.done_gate import has_ralph_pass

    root = _git_repo(tmp_path)
    paths = Paths(root=root)
    paths.ensure()
    _log_keep(paths, "001")
    receipts.record(paths, _receipt(sha="deadbeef"))
    assert has_ralph_pass(paths) is False


def test_the_producers_own_pass_does_not_satisfy_the_ralph_pass(tmp_path: Path) -> None:
    from clk_harness.orchestration.done_gate import has_ralph_pass

    root = _git_repo(tmp_path)
    paths = Paths(root=root)
    paths.ensure()
    _log_keep(paths, "001")
    receipts.record(paths, _receipt(sha=_head(root), producer="analyst", verifier="analyst"))
    assert has_ralph_pass(paths) is False


def test_evaluate_done_gate_uses_the_head_receipt(tmp_path: Path) -> None:
    from clk_harness.orchestration.done_gate import evaluate_done_gate

    root = _git_repo(tmp_path)
    paths = Paths(root=root)
    paths.ensure()
    cfg = {"done_gate": {
        "enabled": True, "require_tests_green": False,
        "require_deliverables": False, "require_qa_pass": False,
        "require_ralph_pass": True,
    }}
    assert evaluate_done_gate(paths, cfg).passed is False
    _log_keep(paths, "001")
    receipts.record(paths, _receipt(sha=_head(root)))
    assert evaluate_done_gate(paths, cfg).passed is True


# --- real git: ExperimentsAPI keep shapes ---------------------------------


def _log_keep(paths: Paths, n: str) -> None:
    """Write the run-log row the loop writes before it keeps."""
    runs = Path(paths.runs)
    runs.mkdir(parents=True, exist_ok=True)
    with (runs / "log.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"n": n, "idea": "x", "score": 0.9, "main_score": 0.0,
                             "outcome": "keep", "reason": "good",
                             "timestamp": "2026-12-26T00:00:00"}) + "\n")


def _state_log(paths: Paths, outcome: str) -> None:
    state = Path(paths.state)
    state.mkdir(parents=True, exist_ok=True)
    with (state / "experiments.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"index": 1, "outcome": outcome}) + "\n")


def test_a_fast_forward_keep_puts_the_receipt_sha_at_head(tmp_path: Path) -> None:
    from clk_harness.experiments import ExperimentsAPI
    from clk_harness.orchestration.done_gate import has_ralph_pass

    root = _git_repo(tmp_path)
    paths = Paths(root=root)
    paths.ensure()
    api = ExperimentsAPI(root)
    exp = api.start("x")
    sha = _commit(exp.worktree, "change")
    _log_keep(paths, exp.n)
    receipts.record_keep(paths, exp.n, sha, "engineer", "qa", True, "pass")
    api.keep(exp.n, 0.9, "good")
    assert _head(root) == sha
    assert has_ralph_pass(paths) is True


def test_a_no_ff_keep_still_counts_the_receipt_as_an_ancestor(tmp_path: Path) -> None:
    from clk_harness.experiments import ExperimentsAPI
    from clk_harness.orchestration.done_gate import has_ralph_pass

    root = _git_repo(tmp_path)
    paths = Paths(root=root)
    paths.ensure()
    api = ExperimentsAPI(root)
    exp = api.start("x")
    _commit(root, "main moved")          # main advances after the branch
    sha = _commit(exp.worktree, "change")
    _log_keep(paths, exp.n)
    receipts.record_keep(paths, exp.n, sha, "engineer", "qa", True, "pass")
    api.keep(exp.n, 0.9, "good")         # --no-ff merge: HEAD is a merge commit
    assert _head(root) != sha
    assert has_ralph_pass(paths) is True


def test_a_commit_after_the_keep_still_counts(tmp_path: Path) -> None:
    from clk_harness.experiments import ExperimentsAPI
    from clk_harness.orchestration.done_gate import has_ralph_pass

    root = _git_repo(tmp_path)
    paths = Paths(root=root)
    paths.ensure()
    api = ExperimentsAPI(root)
    exp = api.start("x")
    sha = _commit(exp.worktree, "change")
    _log_keep(paths, exp.n)
    receipts.record_keep(paths, exp.n, sha, "engineer", "qa", True, "pass")
    api.keep(exp.n, 0.9, "good")
    _commit(root, "after keep")
    assert has_ralph_pass(paths) is True


def test_all_discarded_falls_back_to_the_old_rule(tmp_path: Path) -> None:
    from clk_harness.experiments import ExperimentsAPI
    from clk_harness.orchestration.done_gate import has_ralph_pass

    root = _git_repo(tmp_path)
    paths = Paths(root=root)
    paths.ensure()
    api = ExperimentsAPI(root)
    exp = api.start("x")
    _commit(exp.worktree, "change")
    api.discard(exp.n, 0.1, "worse")
    # A receipts file exists (a fail receipt for the discarded run), but no run
    # was kept, so the old rule applies.
    receipts.record(paths, _receipt(subject=exp.n, sha=_head(root), verdict="fail"))
    _state_log(paths, "discard")
    assert has_ralph_pass(paths) is True


def test_an_old_project_without_receipts_uses_the_old_rule(tmp_path: Path) -> None:
    from clk_harness.orchestration.done_gate import has_ralph_pass

    root = _git_repo(tmp_path)
    paths = Paths(root=root)
    paths.ensure()
    _state_log(paths, "discard")
    assert not (Path(paths.runs) / "receipts.jsonl").is_file()
    assert has_ralph_pass(paths) is True
