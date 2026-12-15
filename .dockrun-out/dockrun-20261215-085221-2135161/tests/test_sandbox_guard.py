"""Tests for the overnight container guard (clk_harness.orchestration.sandbox)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from test_overnight_core import _repo
from test_overnight_wait import (
    FakeGit,
    _FakeEval,
    _FakeProvider,
    _make_runner,
    _scripted,
)

from clk_harness.config import Paths
from clk_harness.orchestration.overnight import (
    OvernightConfig,
    OvernightError,
    OvernightRun,
    load_end_state,
)
from clk_harness.orchestration.sandbox import (
    SandboxRefused,
    in_container,
    require_container,
)
from clk_harness.providers.base import AgentResponse

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git needed")


def _clear_guard_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLK_IN_CONTAINER", raising=False)
    monkeypatch.delenv("CLK_OVERNIGHT_UNSANDBOXED", raising=False)


def test_refused_outside_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import clk_harness.orchestration.sandbox as sandbox_mod

    _clear_guard_env(monkeypatch)
    missing = str(tmp_path / "nope")
    monkeypatch.setattr(sandbox_mod, "MARKER_FILE", missing)
    assert in_container(dockerenv_path=missing) is False
    with pytest.raises(SandboxRefused):
        require_container(dockerenv_path=missing)
    paths = Paths(tmp_path)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="ref"),
        runner=_make_runner(paths, _FakeProvider(_scripted(1))),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
    )
    with pytest.raises(SandboxRefused):
        run.run()


def test_allowed_with_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLK_IN_CONTAINER", "1")
    assert in_container() is True
    assert require_container() is None
    monkeypatch.delenv("CLK_IN_CONTAINER")
    marker = tmp_path / "dockerenv"
    marker.write_text("", encoding="utf-8")
    assert in_container(dockerenv_path=str(marker)) is True
    assert require_container(dockerenv_path=str(marker)) is None


def test_stray_marker_value_falls_back_to_dockerenv(tmp_path: Path) -> None:
    marker = tmp_path / "dockerenv"
    marker.write_text("", encoding="utf-8")
    env = {"CLK_IN_CONTAINER": "0"}
    assert in_container(environ=env, dockerenv_path=str(marker)) is True
    assert in_container(environ=env, dockerenv_path=str(tmp_path / "nope")) is False


def _unsandboxed_run(
    tmp_path: Path, run_name: str, *, allow_unsandboxed: bool
) -> Paths:
    paths = Paths(tmp_path)
    bad = [AgentResponse(ok=False, text="", error="plain failure")] * 9
    run = OvernightRun(
        paths,
        OvernightConfig(run_name=run_name, max_iterations=3, allow_unsandboxed=allow_unsandboxed),
        runner=_make_runner(paths, _FakeProvider(bad)),
        evaluator=_FakeEval(ok=True),
        git=FakeGit(),
    )
    result = run.run(dry_run=False)
    assert result.status == "aborted"  # 3 ordinary failures, no usage wait
    return paths


def test_override_flag_allows_and_records_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import clk_harness.orchestration.sandbox as sandbox_mod

    _clear_guard_env(monkeypatch)
    monkeypatch.setattr(sandbox_mod, "MARKER_FILE", str(tmp_path / "no-dockerenv"))
    paths = _unsandboxed_run(tmp_path, "ovr", allow_unsandboxed=True)
    notes = (paths.state / "overnight" / "ovr" / "notes.md").read_text(encoding="utf-8")
    assert "UNSANDBOXED" in notes
    assert load_end_state(paths, "ovr")["unsandboxed_override"] is not None


def test_override_env_allows_and_records_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import clk_harness.orchestration.sandbox as sandbox_mod

    _clear_guard_env(monkeypatch)
    monkeypatch.setattr(sandbox_mod, "MARKER_FILE", str(tmp_path / "no-dockerenv"))
    monkeypatch.setenv("CLK_OVERNIGHT_UNSANDBOXED", "1")
    paths = _unsandboxed_run(tmp_path, "ovr2", allow_unsandboxed=False)
    notes = (paths.state / "overnight" / "ovr2" / "notes.md").read_text(encoding="utf-8")
    assert "UNSANDBOXED" in notes
    assert load_end_state(paths, "ovr2")["unsandboxed_override"] is not None


def test_dockerfile_sets_marker_and_nonroot() -> None:
    text = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(encoding="utf-8")
    assert "CLK_IN_CONTAINER=1" in text
    users = [
        line.split()[1]
        for line in text.splitlines()
        if line.strip().startswith("USER ")
    ]
    assert users and users[-1] not in ("root", "0")
    assert "clk" in text
    assert "useradd" in text and ("-m" in text or "-d" in text)


@needs_git
def test_live_refused_after_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import clk_harness.orchestration.sandbox as sandbox_mod

    _clear_guard_env(monkeypatch)
    monkeypatch.setattr(sandbox_mod, "MARKER_FILE", str(tmp_path / "no-dockerenv"))
    root = tmp_path / "proj"
    _repo(root)
    paths = Paths(root)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="refused"),
        runner=_make_runner(paths, _FakeProvider(_scripted(1))),
        evaluator=_FakeEval(ok=True),
    )
    with pytest.raises(SandboxRefused):
        run.run()
    branches = subprocess.run(
        ["git", "branch", "--list", "overnight/*"],
        cwd=root, capture_output=True, text=True, check=True,
    )
    assert branches.stdout.strip() == ""


@needs_git
def test_dirty_tree_error_precedes_sandbox_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import clk_harness.orchestration.sandbox as sandbox_mod

    _clear_guard_env(monkeypatch)
    monkeypatch.setattr(sandbox_mod, "MARKER_FILE", str(tmp_path / "no-dockerenv"))
    root = tmp_path / "proj"
    _repo(root)
    (root / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
    paths = Paths(root)
    run = OvernightRun(
        paths,
        OvernightConfig(run_name="dirty-first"),
        runner=_make_runner(paths, _FakeProvider(_scripted(1))),
        evaluator=_FakeEval(ok=True),
    )
    with pytest.raises(OvernightError, match="dirty"):
        run.run()
