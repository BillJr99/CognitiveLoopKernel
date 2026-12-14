"""Tests for the scout task shape (clk_harness.orchestration.crew.shapes)."""

from __future__ import annotations

from pathlib import Path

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
    text = "Found three modules.\n\n## Decisions\n- Use the new parser\n- Ask Bill about the cutoff\n"
    report = shapes.save_report(paths, "t1", text)
    assert report == paths.state / "crew" / "t1" / "report.md"
    saved = report.read_text(encoding="utf-8")
    assert "## Decisions" in saved
    assert shapes.parse_decisions(text) == ["Use the new parser", "Ask Bill about the cutoff"]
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
