"""Test for watcher PR polling behavior."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from test_overnight_core import _FakeProvider, _make_runner

from clk_harness.config import Paths
from clk_harness.orchestration.crew.prmode import PrStatus, _record_pr
from clk_harness.orchestration.crew.state import append_status, create_task
from clk_harness.orchestration.crew.watcher import Watcher

PR_URL = "https://github.com/test/repo/pull/123"


def test_manual_pr_polled_repeatedly_without_duplicate_status(tmp_path: Path) -> None:
    """Keep observing a manual PR without repeating its unchanged status."""
    paths = Paths(tmp_path)

    # Create a PR_OPENED task
    task_id = "test-pr-task"
    task = create_task(paths, task_id, title="Test PR Task", shape="crew", branch="test-branch")
    _record_pr(paths, task, PR_URL)

    # Set PR_OPENED status
    append_status(paths, task_id, "PR_OPENED", "test PR opened")

    # Mock poll_pr to return PR_OPENED status
    with patch('clk_harness.orchestration.crew.watcher.poll_pr') as mock_poll_pr:
        mock_poll_pr.return_value = PrStatus(state="OPEN", available=True, target=PR_URL)

        # Create watcher with pr_yolo=False
        watcher = Watcher(
            paths,
            pr_runner=_make_runner(paths, _FakeProvider([])),
            pr_yolo=False
        )

        # First tick - should poll the task
        watcher.tick()

        # Verify poll_pr was called
        mock_poll_pr.assert_called_once()

        # An unchanged response should not grow the log.
        mock_poll_pr.reset_mock()
        watcher.tick()

        mock_poll_pr.assert_called_once()
        lines = _status_markers(paths, task_id)
        assert sum("PR_POLLED" in line for line in lines) == 1


def test_pr_waiting_task_polled_repeatedly(tmp_path: Path) -> None:
    """Test that PR_WAITING tasks are polled repeatedly (current behavior)."""
    paths = Paths(tmp_path)

    # Create a PR_WAITING task
    task_id = "test-pr-waiting"
    task = create_task(paths, task_id, title="Test PR Waiting Task", shape="crew", branch="test-branch")
    _record_pr(paths, task, PR_URL)

    # Set PR_WAITING status
    append_status(paths, task_id, "PR_WAITING", "test PR waiting")

    # Mock poll_pr to return PR_WAITING status
    with patch('clk_harness.orchestration.crew.watcher.poll_pr') as mock_poll_pr:
        mock_poll_pr.return_value = PrStatus(state="OPEN", available=True, target=PR_URL)

        # Create watcher with pr_yolo=False
        watcher = Watcher(
            paths,
            pr_runner=_make_runner(paths, _FakeProvider([])),
            pr_yolo=False
        )

        # First tick - should poll the task
        watcher.tick()
        mock_poll_pr.assert_called_once()

        # Second tick - should poll the task again (current behavior)
        mock_poll_pr.reset_mock()
        watcher.tick()
        mock_poll_pr.assert_called_once()


def _yolo_watcher(paths: Path):
    from clk_harness.orchestration.crew.watcher import Watcher

    return Watcher(
        paths,
        pr_runner=_make_runner(paths, _FakeProvider([])),
        pr_yolo=True,
    )


def _status_markers(paths: Paths, task_id: str) -> list:
    from clk_harness.orchestration.crew.state import task_dir

    text = (task_dir(paths, task_id) / "status.log").read_text(encoding="utf-8")
    return [line for line in text.splitlines() if line.strip()]


def test_yolo_closed_pr_recorded_once_and_dropped(tmp_path: Path) -> None:
    """A CLOSED PR is terminal: one PR_CLOSED line, then out of the poll set."""
    from clk_harness.orchestration.crew import prmode

    paths = Paths(tmp_path)
    task = create_task(paths, "t-closed", title="T", shape="crew", branch="b")
    _record_pr(paths, task, PR_URL)
    append_status(paths, "t-closed", "PR_OPENED", "opened")
    with patch("clk_harness.orchestration.crew.watcher.poll_pr") as mock_poll_pr:
        mock_poll_pr.return_value = prmode.PrStatus(
            state="CLOSED", merge_state="", merged=False, available=True, target=PR_URL
        )
        watcher = _yolo_watcher(paths)
        watcher.tick()
        watcher.tick()
    assert mock_poll_pr.call_count == 1
    lines = _status_markers(paths, "t-closed")
    assert sum("PR_CLOSED" in line for line in lines) == 1
    assert not any("PR_WAITING" in line for line in lines)


def test_yolo_blocked_pr_appends_waiting_only_once(tmp_path: Path) -> None:
    """A persistently not-green PR must not grow status.log on every tick."""
    from clk_harness.orchestration.crew import prmode

    paths = Paths(tmp_path)
    task = create_task(paths, "t-blocked", title="T", shape="crew", branch="b")
    _record_pr(paths, task, PR_URL)
    append_status(paths, "t-blocked", "PR_OPENED", "opened")
    with patch("clk_harness.orchestration.crew.watcher.poll_pr") as mock_poll_pr:
        mock_poll_pr.return_value = prmode.PrStatus(
            state="OPEN", merge_state="BLOCKED", merged=False, available=True, target=PR_URL
        )
        watcher = _yolo_watcher(paths)
        watcher.tick()
        watcher.tick()
        watcher.tick()
    lines = _status_markers(paths, "t-blocked")
    assert sum("PR_WAITING" in line for line in lines) == 1


def test_yolo_unavailable_pr_appends_waiting_only_once(tmp_path: Path) -> None:
    """An unanswerable `gh` must not grow status.log on every tick either."""
    from clk_harness.orchestration.crew import prmode

    paths = Paths(tmp_path)
    task = create_task(paths, "t-unavail", title="T", shape="crew", branch="b")
    _record_pr(paths, task, PR_URL)
    append_status(paths, "t-unavail", "PR_OPENED", "opened")
    with patch("clk_harness.orchestration.crew.watcher.poll_pr") as mock_poll_pr:
        mock_poll_pr.return_value = prmode.PrStatus(available=False)
        watcher = _yolo_watcher(paths)
        watcher.tick()
        watcher.tick()
    lines = _status_markers(paths, "t-unavail")
    assert sum("PR_WAITING" in line for line in lines) == 1
