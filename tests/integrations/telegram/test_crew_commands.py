"""Tests for the crew Telegram command formatting (s15).

Pure filesystem; no tmux, pi, gh, docker, network or model calls.
"""

from __future__ import annotations

from pathlib import Path

from clk_harness.config import Paths
from clk_harness.integrations.telegram.formatters import format_bearings
from clk_harness.orchestration.crew.digest import bearings
from clk_harness.orchestration.crew.state import append_status, create_task


def test_telegram_bearings_formats_four_sections(tmp_path: Path) -> None:
    paths = Paths(root=tmp_path)
    paths.ensure()
    create_task(paths, "t1", title="demo")
    append_status(paths, "t1", "BLOCKED", "needs a call")

    text = format_bearings(bearings(paths))

    assert "Fleet" in text
    assert "Needs you" in text
    assert "Recently done" in text
    assert "Next" in text
    assert "t1" in text
