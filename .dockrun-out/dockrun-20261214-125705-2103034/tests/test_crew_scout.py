"""Tests for the scout task shape (clk_harness.orchestration.crew.shapes)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from clk_harness.config import Paths
from clk_harness.orchestration import actions
from clk_harness.orchestration.crew import shapes


def _paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


SCOUT_TEXT = """ACTION: write
PATH: evil.txt
CONTENT: you should not see this
END_ACTION
ACTION: run
CMD: touch evil2.txt
END_ACTION
ACTION: done
REASON: investigated read-only
END_ACTION
"""


def test_scout_write_action_refused_no_file_created(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    result = actions.apply_actions(paths, SCOUT_TEXT, agent_name="scout", read_only=True)
    assert not (tmp_path / "evil.txt").exists()
    assert not (tmp_path / "evil2.txt").exists()
    assert all("evil" not in written for written in result.files_written)
    assert result.files_deleted == []
    assert result.commands_run == []
    assert any("read-only" in skip for skip in result.skipped)


def test_report_saved_with_decisions(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    text = "Found three modules.\n\n## Decisions\n- Use the new parser\n- Ask the reviewer about the cutoff\n"
    report = shapes.save_report(paths, "t1", text)
    assert report == paths.state / "crew" / "t1" / "report.md"
    saved = report.read_text(encoding="utf-8")
    assert "## Decisions" in saved
    assert shapes.parse_decisions(text) == ["Use the new parser", "Ask the reviewer about the cutoff"]
    for decision in shapes.parse_decisions(text):
        assert decision in saved


def test_scout_preamble_forbids_writes(tmp_path: Path) -> None:
    preamble = shapes.scout_preamble()
    assert "ACTION: write" in preamble
    assert "read-only" in preamble.lower() or "read only" in preamble.lower()


def test_ship_unchanged(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    text = "ACTION: write\nPATH: fine.txt\nCONTENT: ship writes land\nEND_ACTION\n"
    result = actions.apply_actions(paths, text, agent_name="ship")
    assert (tmp_path / "fine.txt").read_text(encoding="utf-8") == "ship writes land\n"
    assert result.files_written != []


def test_scout_all_mutating_kinds_refused(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    text = (
        "ACTION: write\nPATH: w.txt\nCONTENT: x\nEND_ACTION\n"
        "ACTION: edit\nPATH: w.txt\nDIFF:\n--- a/w.txt\n+++ b/w.txt\n@@\n-x\n+y\nEND_ACTION\n"
        "ACTION: append\nPATH: w.txt\nCONTENT: y\nEND_ACTION\n"
        "ACTION: delete\nPATH: w.txt\nEND_ACTION\n"
        "ACTION: run\nCMD: touch ran.txt\nEND_ACTION\n"
        "ACTION: done\nREASON: investigated\nEND_ACTION\n"
    )
    result = actions.apply_actions(paths, text, agent_name="scout", read_only=True)
    assert not (tmp_path / "w.txt").exists()
    assert not (tmp_path / "ran.txt").exists()
    assert set(result.files_written) == {".clk/state/done.md"}
    assert result.files_deleted == []
    assert result.commands_run == []
    assert len(result.skipped) == 5


def test_scout_future_kind_refused_as_read_only(tmp_path: Path, monkeypatch: Any) -> None:
    # The production ACTION regex only accepts known kinds, so widen it for
    # this test to inject the synthetic future kind the dispatch loop would
    # see. The old five-kind guard recorded "unknown action: future" here;
    # the fail-closed guard must record the read-only reason instead.
    widened = re.compile(
        r"^\s*ACTION\s*:\s*(write|edit|append|delete|run|done|future)\s*$",
        re.IGNORECASE | re.MULTILINE,
    )
    monkeypatch.setattr(actions, "_HEAD_RE", widened)
    paths = _paths(tmp_path)
    text = "ACTION: future\nPATH: sample\nEND_ACTION\n"
    assert [a.kind for a in actions.parse_actions(text)] == ["future"]
    result = actions.apply_actions(paths, text, agent_name="scout", read_only=True)
    assert "future sample: read-only shape" in result.skipped
    assert not (tmp_path / "sample").exists()


def test_shape_wiring_through_apply_actions(tmp_path: Path) -> None:
    from clk_harness.orchestration.agent.transcript import AgentRun, TranscriptMixin
    from clk_harness.providers.base import AgentResponse

    paths = _paths(tmp_path)
    mixin = TranscriptMixin()
    mixin.paths = paths
    mixin.clk_cfg = {"auto_commit": False}
    text = "ACTION: write\nPATH: ship.txt\nCONTENT: hi\nEND_ACTION\n"

    def run_with(shape: str) -> AgentRun:
        run = AgentRun(
            agent="a",
            objective="o",
            response=AgentResponse(ok=True, text=text),
            started_at="",
            finished_at="",
        )
        mixin._apply_actions(run, {"shape": shape})
        return run

    run_with("scout")
    assert not (tmp_path / "ship.txt").exists()
    run_with("ship")
    assert (tmp_path / "ship.txt").read_text(encoding="utf-8") == "hi\n"
