"""Tests for the pure crew digest (clk_harness.orchestration.crew.digest).

All fakes: injected clock, a tmp Paths, and the real file layout under
``.clk/state/crew``. No tmux, no pi, no gh, no docker, no network, no
model call, no git.
"""

from __future__ import annotations

import json
from pathlib import Path

from clk_harness.config import Paths
from clk_harness.orchestration.crew import digest
from clk_harness.orchestration.crew.shapes import save_report
from clk_harness.orchestration.crew.state import (
    append_status,
    create_task,
    crew_dir,
)


def _paths(tmp_path: Path) -> Paths:
    return Paths(tmp_path)


def _clock(ts: str):
    return lambda: ts


def test_bearings_four_sections(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    create_task(
        paths,
        "open",
        title="Ship the fleet",
        shape="ship",
        backend="tmux",
        branch="clk/open",
        clock=_clock("2026-12-14T00:00:01"),
    )
    create_task(
        paths,
        "blocked",
        title="Blocked task",
        shape="ship",
        backend="headless",
        branch="clk/blocked",
        clock=_clock("2026-12-14T00:00:02"),
    )
    append_status(paths, "blocked", "BLOCKED", "waiting on a review", clock=_clock("2026-12-14T00:00:03"))
    create_task(
        paths,
        "done",
        title="Finished task",
        shape="ship",
        backend="tmux",
        branch="clk/done",
        clock=_clock("2026-12-14T00:00:04"),
    )
    append_status(paths, "done", "DONE", "shipped the thing", clock=_clock("2026-12-14T00:00:05"))
    create_task(
        paths,
        "asking",
        title="Asking task",
        shape="ship",
        backend="tmux",
        branch="clk/asking",
        clock=_clock("2026-12-14T00:00:06"),
    )
    append_status(paths, "asking", "NEEDS_DECISION", "pick a backend", clock=_clock("2026-12-14T00:00:07"))

    result = digest.bearings(paths)
    text = result.text
    for header in ("Fleet", "Needs you", "Recently done", "Next"):
        assert header in text

    data = result.to_dict()
    assert set(data) == {"fleet", "needs_you", "recently_done", "next"}

    fleet_ids = {entry["id"] for entry in data["fleet"]}
    assert {"open", "blocked", "done", "asking"} <= fleet_ids

    needs = {entry["id"] for entry in data["needs_you"]}
    assert "blocked" in needs
    assert "asking" in needs
    assert "open" not in needs

    done_ids = {entry["id"] for entry in data["recently_done"]}
    assert done_ids == {"done"}

    next_ids = {entry["id"] for entry in data["next"]}
    assert "open" in next_ids
    assert "blocked" not in next_ids
    assert "done" not in next_ids

    # JSON is a real serialization of the same four sections.
    assert json.loads(result.to_json()) == data


def test_ahoy_orders_open_decisions_by_impact(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    # A scout whose report records open questions (lowest impact).
    create_task(paths, "scout", title="Scout the codebase", shape="scout", clock=_clock("2026-12-14T00:00:01"))
    save_report(
        paths,
        "scout",
        "Looked around.\n\n## Decisions\n- Which backend fits?\n",
    )
    # A task with an open decision (middle impact).
    create_task(paths, "asking", title="Asking task", shape="ship", clock=_clock("2026-12-14T00:00:02"))
    append_status(paths, "asking", "NEEDS_DECISION", "pick a backend", clock=_clock("2026-12-14T00:00:03"))
    # A blocked task (highest impact).
    create_task(paths, "blocked", title="Blocked task", shape="ship", clock=_clock("2026-12-14T00:00:04"))
    append_status(paths, "blocked", "BLOCKED", "waiting on a review", clock=_clock("2026-12-14T00:00:05"))

    result = digest.ahoy(paths, "2000-01-01T00:00:00")
    impacts = [entry["impact"] for entry in result.decisions]
    assert impacts == ["blocked", "needs-decision", "scout"]
    assert [entry["task"] for entry in result.decisions] == ["blocked", "asking", "scout"]
    # The recap is empty (no activity after the operator's last message).
    assert result.recap == []
    assert "blocked" in result.text
    assert "needs-decision" in result.text
    assert "scout" in result.text


def test_ahoy_first_message_falls_back_to_bearings(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    create_task(paths, "open", title="Ship the fleet", shape="ship", clock=_clock("2026-12-14T00:00:01"))
    create_task(paths, "done", title="Finished task", shape="ship", clock=_clock("2026-12-14T00:00:02"))
    append_status(paths, "done", "DONE", "shipped", clock=_clock("2026-12-14T00:00:03"))

    baseline = digest.bearings(paths).text
    for since in (None, ""):
        result = digest.ahoy(paths, since)
        # No operator message yet: the recap falls back to the bearings digest.
        assert result.recap == []
        assert result.text == baseline
        assert "Fleet" in result.text
        assert "Recently done" in result.text


def test_quiet_and_afk_persist(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    mode_file = crew_dir(paths) / digest.MODE_FILE

    assert digest.get_mode(paths) == digest.Mode()
    assert not mode_file.exists()

    first = digest.set_mode(paths, quiet=True)
    assert first.quiet is True
    assert first.afk is False
    assert digest.get_mode(paths).quiet is True
    assert json.loads(mode_file.read_text(encoding="utf-8")) == {"quiet": True, "afk": False}

    second = digest.set_mode(paths, afk=True)
    assert second.quiet is True
    assert second.afk is True
    assert digest.get_mode(paths).afk is True
    assert json.loads(mode_file.read_text(encoding="utf-8")) == {"quiet": True, "afk": True}

    third = digest.set_mode(paths, quiet=False)
    assert third.quiet is False
    assert third.afk is True

    # A corrupt mode file falls back to the defaults rather than raising.
    mode_file.write_text("{not json", encoding="utf-8")
    assert digest.get_mode(paths) == digest.Mode()
