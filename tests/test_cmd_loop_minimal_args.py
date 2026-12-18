"""cmd_loop must accept the minimal Namespace that kickoff passes."""
import argparse
from pathlib import Path

import pytest

from clk_harness import cli


def test_cmd_loop_minimal_namespace_has_no_missing_attrs(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    seen = {}

    class _Loop:
        def __init__(self, *a, **kw):
            seen.update(kw)

        def run(self, *a, **kw):
            return []

    monkeypatch.setattr(cli, "RalphLoop", _Loop)
    monkeypatch.setattr(cli, "_ensure_initialized", lambda p: True)
    monkeypatch.setattr(cli, "init_log_file", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_make_runner", lambda p: object())
    monkeypatch.setattr(cli, "_make_evaluator", lambda p: object())
    monkeypatch.setattr(cli, "_score_main_branch", lambda *a, **k: 0.0)
    try:
        cli.cmd_loop(argparse.Namespace(mode="ralph", max_iterations=1, dry_run=False))
    except AttributeError as exc:  # the regression under test
        pytest.fail(f"cmd_loop needs args the caller does not pass: {exc}")
    except Exception:
        pass
