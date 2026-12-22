"""Test for watcher PR polling behavior."""

from __future__ import annotations

from pathlib import Path
import tempfile
from unittest.mock import Mock, patch

import pytest
from test_overnight_core import FakeGit, _FakeEval, _FakeProvider, _make_runner

from clk_harness.config import Paths
from clk_harness.orchestration.crew.state import CrewTask, create_task, append_status
from clk_harness.orchestration.crew.watcher import Watcher
from clk_harness.providers.base import AgentResponse


def test_pr_opened_task_polled_once_only(tmp_path: Path) -> None:
    """Test that PR_OPENED tasks are polled only once when pr_yolo is False."""
    paths = Paths(tmp_path)
    
    # Create a PR_OPENED task
    task_id = "test-pr-task"
    create_task(paths, task_id, title="Test PR Task", shape="crew", branch="test-branch")
    
    # Set PR_OPENED status
    append_status(paths, task_id, "PR_OPENED", "test PR opened")
    
    # Mock poll_pr to return PR_OPENED status
    with patch('clk_harness.orchestration.crew.watcher.poll_pr') as mock_poll_pr:
        mock_poll_pr.return_value = Mock(
            merged=False,
            state="OPEN",
            number=123,
            title="Test PR",
            html_url="https://github.com/test/repo/pull/123"
        )
        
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
        
        # Second tick - should not poll the task again (should be dropped from poll set)
        mock_poll_pr.reset_mock()
        watcher.tick()
        
        # Verify poll_pr was NOT called again
        mock_poll_pr.assert_not_called()


def test_pr_waiting_task_polled_repeatedly(tmp_path: Path) -> None:
    """Test that PR_WAITING tasks are polled repeatedly (current behavior)."""
    paths = Paths(tmp_path)
    
    # Create a PR_WAITING task
    task_id = "test-pr-waiting"
    create_task(paths, task_id, title="Test PR Waiting Task", shape="crew", branch="test-branch")
    
    # Set PR_WAITING status
    append_status(paths, task_id, "PR_WAITING", "test PR waiting")
    
    # Mock poll_pr to return PR_WAITING status
    with patch('clk_harness.orchestration.crew.watcher.poll_pr') as mock_poll_pr:
        mock_poll_pr.return_value = Mock(
            merged=False,
            state="OPEN",
            number=123,
            title="Test PR",
            html_url="https://github.com/test/repo/pull/123"
        )
        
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