"""Tests for the legacy logging shim clk_harness/utils/logging_utils.py."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from clk_harness.utils import logging_utils


@pytest.fixture
def log_dir(tmp_path: Path) -> Path:
    yield tmp_path / "logs"
    logging_utils.close_log()


def test_legacy_helpers_are_reexported() -> None:
    for name in ("log", "log_exception", "init_log_file", "close_log", "current_log_path", "get_logger"):
        assert callable(getattr(logging_utils, name))


def test_init_log_file_opens_a_file_and_remembers_it(log_dir: Path) -> None:
    path = logging_utils.init_log_file(log_dir)
    assert path.parent == log_dir
    assert path.exists()
    assert logging_utils.current_log_path() == path


def test_log_writes_the_historic_line_format(log_dir: Path) -> None:
    path = logging_utils.init_log_file(log_dir)
    logging_utils.log("hello world")
    text = path.read_text(encoding="utf-8")
    assert "[INFO]" in text
    assert "hello world" in text


def test_log_exception_writes_the_error(log_dir: Path) -> None:
    path = logging_utils.init_log_file(log_dir)
    logging_utils.log_exception("where", ValueError("boom"))
    text = path.read_text(encoding="utf-8")
    assert "[ERROR]" in text
    assert "ValueError" in text
    assert "boom" in text


def test_close_log_stops_writing_to_the_file(log_dir: Path) -> None:
    path = logging_utils.init_log_file(log_dir)
    logging_utils.close_log()
    assert logging_utils.current_log_path() == path
    logging_utils.log("after close")
    assert "after close" not in path.read_text(encoding="utf-8")


def test_get_logger_folds_the_package_prefix() -> None:
    assert logging_utils.get_logger("clk_harness.utils") is logging.getLogger("clk.utils")
    assert logging_utils.get_logger("clk_harness") is logging.getLogger("clk")
