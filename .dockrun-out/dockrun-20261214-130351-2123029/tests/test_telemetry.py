"""Unit tests for the per-cycle telemetry counters, verdict stamping and emit."""

from __future__ import annotations

import json
import threading

import pytest

from clk_harness.config import Paths
from clk_harness.orchestration.done_gate import DoneGateVerdict
from clk_harness.orchestration.evaluator import CheckResult, EvalResult
from clk_harness.orchestration.telemetry import CycleTelemetry
from clk_harness.utils.activity_log import close_all


@pytest.fixture
def paths(tmp_path):
    p = Paths(root=tmp_path)
    yield p
    close_all()


def _eval(ok=True, failed=0, weak=False):
    checks = [CheckResult(command="pytest", ok=True, rc=0, output="")]
    checks += [
        CheckResult(command=f"check{i}", ok=False, rc=1, output="bad")
        for i in range(failed)
    ]
    return EvalResult(ok=ok, checks=checks, weak=weak)


def test_a_fresh_cycle_is_all_zeroes():
    d = CycleTelemetry().as_dict()
    for key in ("stages_run", "stages_ok", "actions_applied", "files_written", "commits",
                "refine_rounds", "consensus_runs", "quality_retries", "noop_redispatches",
                "qa_exchanges", "eval_failures"):
        assert d[key] == 0, key
    assert d["eval_ran"] is False
    assert d["done_gate_requested"] is False


def test_counters_accumulate():
    t = CycleTelemetry()
    t.add_actions(2)
    t.add_files(3)
    t.add_commit()
    t.add_refine_round(2)
    t.add_consensus_run()
    t.add_quality_retry(4)
    t.add_noop_redispatch(2)
    t.add_qa_exchange(3)
    t.record_stage(ok=True)
    t.record_stage(ok=False)
    d = t.as_dict()
    assert d["actions_applied"] == 2
    assert d["files_written"] == 3
    assert d["commits"] == 1
    assert d["refine_rounds"] == 2
    assert d["consensus_runs"] == 1
    assert d["quality_retries"] == 4
    assert d["noop_redispatches"] == 2
    assert d["qa_exchanges"] == 3
    assert d["stages_run"] == 2
    assert d["stages_ok"] == 1


def test_counters_are_thread_safe():
    t = CycleTelemetry()

    def bump():
        for _ in range(1000):
            t.add_actions()
            t.add_files()

    threads = [threading.Thread(target=bump) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    d = t.as_dict()
    assert d["actions_applied"] == 8000
    assert d["files_written"] == 8000


def test_record_eval_stamps_the_verdict_and_failures():
    t = CycleTelemetry()
    t.record_eval(_eval(ok=True, failed=2), weak=True)
    d = t.as_dict()
    assert d["eval_ran"] is True
    assert d["eval_ok"] is True
    assert d["eval_failures"] == 2
    assert d["eval_weak"] is True


def test_record_eval_tolerates_a_non_eval_result():
    t = CycleTelemetry()
    t.record_eval(object())
    d = t.as_dict()
    assert d["eval_ran"] is True
    assert d["eval_ok"] is None
    assert d["eval_failures"] == 0


def test_record_done_gate_stamps_pass_and_failures():
    t = CycleTelemetry()
    t.record_done_gate(DoneGateVerdict(passed=False, failures=["tests_red", "no_qa_pass"]))
    d = t.as_dict()
    assert d["done_gate_requested"] is True
    assert d["done_gate_passed"] is False
    assert d["done_gate_failures"] == ["tests_red", "no_qa_pass"]
    t.record_done_gate(DoneGateVerdict(passed=True))
    assert t.as_dict()["done_gate_passed"] is True


def test_record_done_gate_tolerates_a_non_verdict():
    t = CycleTelemetry()
    t.record_done_gate(object())
    d = t.as_dict()
    assert d["done_gate_requested"] is True
    assert d["done_gate_passed"] is None
    assert d["done_gate_failures"] == []


def test_render_line_reports_counters_and_verdicts():
    t = CycleTelemetry(n=3, max_cycles=10, phase="refine", workflow="ralph")
    t.add_actions(5)
    t.add_files(2)
    t.add_commit()
    t.add_refine_round(2)
    t.add_consensus_run()
    t.add_quality_retry(4)
    t.add_noop_redispatch(2)
    t.add_qa_exchange(3)
    t.record_stage(ok=True)
    t.record_stage(ok=False)
    t.record_eval(_eval(ok=True))
    t.record_done_gate(DoneGateVerdict(passed=False, failures=["tests_red", "no_qa_pass"]))
    line = t.render_line()
    assert "cycle 3/10" in line
    assert "phase refine" in line
    assert "stages 2 (1 ok)" in line
    assert "actions 5" in line
    assert "files 2" in line
    assert "commits 1" in line
    assert "refine 2r" in line
    assert "consensus 1" in line
    assert "q&a 3" in line
    assert "eval PASS" in line
    assert "done-gate REJECT(tests_red,no_qa_pass)" in line
    assert "retries 4" in line
    assert "noop 2" in line


def test_render_line_marks_a_missing_done_gate():
    assert "done-gate -" in CycleTelemetry().render_line()


def test_emit_writes_an_activity_event_and_returns_the_line(paths):
    t = CycleTelemetry(n=1, max_cycles=3, phase="plan")
    t.add_actions(2)
    t.record_eval(_eval(ok=True))
    line = t.emit(paths, to_stdout=False)
    assert line == t.render_line()
    rows = [
        json.loads(row)
        for row in (paths.logs / "activity.jsonl").read_text(encoding="utf-8").splitlines()
        if row.strip()
    ]
    assert rows[-1]["event"] == "loop_cycle_summary"
    assert rows[-1]["n"] == 1
    assert rows[-1]["max_cycles"] == 3
    assert rows[-1]["actions_applied"] == 2
    assert rows[-1]["eval_ok"] is True


def test_emit_prints_only_when_asked(paths, capsys):
    t = CycleTelemetry(n=2)
    t.emit(paths, to_stdout=True)
    assert "cycle 2" in capsys.readouterr().out
    t.emit(paths, to_stdout=False)
    assert capsys.readouterr().out == ""


def test_emit_without_paths_returns_the_line():
    line = CycleTelemetry(n=4).emit(None, to_stdout=False)
    assert line == "cycle 4 | stages 0 (0 ok) | actions 0 | done-gate -"


def test_emit_survives_a_logging_failure(paths, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr("clk_harness.orchestration.telemetry.log_event", boom)
    assert CycleTelemetry(n=1).emit(paths, to_stdout=False).startswith("cycle 1")
