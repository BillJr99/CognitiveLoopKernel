"""Slice 3: receipts for kept results (clk-omega-ideas)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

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


def _git_repo(tmp_path: Path):
    from clk_harness.git_ops import init_repo

    root = tmp_path / "repo"
    root.mkdir()
    init_repo(root)
    subprocess.run(["git", "config", "user.email", "t@e"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)
    (root / "app.py").write_text("x=1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True,
    ).stdout.strip()
    paths = Paths(root=root)
    paths.ensure()
    return paths, sha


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


# --- the four rules --------------------------------------------------------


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
    assert receipts.blocks(paths, "abc123") is False


def test_one_failed_receipt_blocks(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    receipts.record(paths, _receipt(verifier="command", kind="command", strength="strong", verdict="pass"))
    assert receipts.blocks(paths, "abc123") is False
    receipts.record(paths, _receipt(verifier="critic", verdict="fail"))
    assert receipts.blocks(paths, "abc123") is True


def test_passes_do_not_outvote(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    receipts.record(paths, _receipt(verifier="command", kind="command", strength="strong", verdict="pass"))
    receipts.record(paths, _receipt(verifier="qa", verdict="pass"))
    receipts.record(paths, _receipt(verifier="critic", verdict="fail"))
    assert receipts.blocks(paths, "abc123") is True


def test_record_keep_writes_a_command_and_a_model_receipt(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    rs = receipts.record_keep(
        paths, "001", "abc123", producer="analyst", verifier="critic",
        gate_ok=True, model_ok=True, when="2026-12-26T00:00:00",
    )
    assert [r.kind for r in rs] == ["command", "model"]
    assert [r.strength for r in rs] == ["strong", "weak"]
    assert all(r.subject == "001" and r.sha == "abc123" for r in rs)
    assert all(r.producer == "analyst" for r in rs)
    assert [r.verifier for r in rs] == ["command", "critic"]
    assert receipts.has_verification(paths, "abc123") is True


def test_record_keep_marks_a_failed_gate_and_a_failed_model(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    rs = receipts.record_keep(
        paths, "001", "abc123", producer="analyst", verifier="critic",
        gate_ok=False, model_ok=False, when="2026-12-26T00:00:00",
    )
    assert [r.verdict for r in rs] == ["fail", "fail"]
    assert receipts.blocks(paths, "abc123") is True


# --- done_gate uses the HEAD receipt --------------------------------------


def test_a_receipt_for_head_satisfies_the_ralph_pass(tmp_path: Path) -> None:
    from clk_harness.orchestration.done_gate import has_ralph_pass

    paths, sha = _git_repo(tmp_path)
    assert has_ralph_pass(paths) is False
    receipts.record(paths, _receipt(sha=sha))
    assert has_ralph_pass(paths) is True


def test_a_receipt_for_another_sha_does_not_satisfy_the_ralph_pass(tmp_path: Path) -> None:
    from clk_harness.orchestration.done_gate import has_ralph_pass

    paths, _sha = _git_repo(tmp_path)
    receipts.record(paths, _receipt(sha="deadbeef"))
    assert has_ralph_pass(paths) is False


def test_the_producers_own_pass_does_not_satisfy_the_ralph_pass(tmp_path: Path) -> None:
    from clk_harness.orchestration.done_gate import has_ralph_pass

    paths, sha = _git_repo(tmp_path)
    receipts.record(paths, _receipt(sha=sha, producer="analyst", verifier="analyst"))
    assert has_ralph_pass(paths) is False


def test_evaluate_done_gate_uses_the_head_receipt(tmp_path: Path) -> None:
    from clk_harness.orchestration.done_gate import evaluate_done_gate

    paths, sha = _git_repo(tmp_path)
    cfg = {"done_gate": {
        "enabled": True, "require_tests_green": False,
        "require_deliverables": False, "require_qa_pass": False,
        "require_ralph_pass": True,
    }}
    assert evaluate_done_gate(paths, cfg).passed is False
    receipts.record(paths, _receipt(sha=sha))
    assert evaluate_done_gate(paths, cfg).passed is True
