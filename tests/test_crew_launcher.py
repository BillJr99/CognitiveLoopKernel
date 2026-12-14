"""Tests for the pi crewmate launcher (s07)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

from clk_harness.config import Paths
from clk_harness.orchestration.crew.backends import HeadlessBackend
from clk_harness.orchestration.crew.launchers import PiLauncher, build_brief, command_for
from clk_harness.orchestration.crew.modes import ShipPolicy
from clk_harness.orchestration.crew.state import CrewTask


class FakeBackend:
    """Records spawn arguments instead of starting a process."""

    kind = "fake"

    def __init__(self) -> None:
        self.spawned = []

    def available(self) -> bool:
        return True

    def spawn(self, task_id, cmd, cwd, env=None):
        self.spawned.append({"task_id": task_id, "cmd": list(cmd), "cwd": Path(cwd), "env": dict(env or {})})
        from clk_harness.orchestration.crew.backends import BackendHandle

        return BackendHandle(kind=self.kind, task_id=task_id, pid=os.getpid())


class FakeRunner:
    """Runs argv with subprocess while recording it."""

    def __init__(self) -> None:
        self.commands = []

    def popen(self, cmd, **kwargs):
        self.commands.append((list(cmd), kwargs))
        return subprocess.Popen(cmd, **kwargs)

    def run(self, cmd, **kwargs):
        self.commands.append((list(cmd), kwargs))
        return subprocess.run(cmd, **kwargs)


def _task(**kwargs) -> CrewTask:
    base = {"id": "t1", "title": "Fix the parser", "profile": "deep"}
    base.update(kwargs)
    return CrewTask(**base)


def test_command_uses_model_from_profile() -> None:
    backend = FakeBackend()
    launcher = PiLauncher(backend, command="pi", profiles={"deep": "example/model"})
    cmd = launcher.command_for(_task(), env={})
    assert cmd[0] == "pi"
    assert cmd[1:3] == ["--model", "example/model"]


def test_command_has_no_default_model(tmp_path: Path) -> None:
    cmd = PiLauncher(FakeBackend(), command="pi").command_for(
        _task(profile=None), env={}
    )
    assert "--model" not in cmd


def test_launch_passes_only_the_task_env_overlay(tmp_path: Path) -> None:
    backend = FakeBackend()
    launcher = PiLauncher(backend, command=sys.executable)
    paths = Paths(tmp_path / "project")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    fake = tmp_path / "fake.py"
    fake.write_text("import sys\n", encoding="utf-8")
    launcher.launch(_task(worktree=str(worktree)), paths=paths, brief_path=fake)
    assert set(backend.spawned[-1]["env"]) == {"CLK_TASK_ID", "CLK_CREW_DIR", "CLK_BRIEF_PATH"}


def test_command_resolves_local_pi_only_when_executable(tmp_path: Path, monkeypatch) -> None:
    local = tmp_path / ".clk" / "tools" / "pi" / "bin" / "pi"
    local.parent.mkdir(parents=True)
    local.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    local.chmod(0o755)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    cmd = command_for(
        _task(worktree=str(tmp_path)), workdir=tmp_path,
        default_model="example/model",
    )
    assert cmd[0] == str(local)
    assert cmd[1:3] == ["--model", "example/model"]


def test_command_raises_when_pi_is_missing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    empty = tmp_path / "empty"
    empty.mkdir()
    try:
        command_for(_task(worktree=str(empty)), workdir=empty)
    except ValueError as exc:
        assert "pi CLI not found" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_launch_without_paths_raises() -> None:
    try:
        PiLauncher(FakeBackend()).launch(_task(), paths=None)
    except ValueError as exc:
        assert "needs Paths" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_brief_contains_marker_paths_and_objective(tmp_path: Path) -> None:
    brief = build_brief(_task(id="marker-task", title="Make the detector pass"))
    assert "Make the detector pass" in brief
    assert ".clk/state/crew/marker-task/" in brief
    assert "DONE" in brief
    assert "BLOCKED" in brief


def test_default_ship_policy_is_public(tmp_path: Path) -> None:
    brief = build_brief(_task(id="marker-task", title="Make the detector pass"))
    assert "Ship policy:" in brief
    assert "commit the result on the task branch" in brief
    assert "Do not merge." in brief
    assert "marker protocol" in brief.lower()

    target = tmp_path / "brief.md"
    target.write_text(brief, encoding="utf-8")
    assert target.read_text(encoding="utf-8") == brief


def test_direct_pr_policy_names_the_branch_and_actions() -> None:
    brief = build_brief(_task(id="feat-1"), ShipPolicy(mode="direct-pr", branch_prefix="feat/"))
    assert "Ship policy (direct-pr):" in brief
    assert "push feat/feat-1 and open a PR" in brief
    assert "do not merge" in brief


def test_direct_pr_manual_and_yolo_policy_names_them() -> None:
    brief = build_brief(
        _task(id="feat-2"),
        ShipPolicy(mode="direct-pr", branch_prefix="feat/", pr_manual=True, yolo=True),
    )
    assert "push feat/feat-2 and open a PR" in brief
    assert "write the PR title and body yourself" in brief
    assert "merge without asking" in brief


def test_launch_writes_the_direct_pr_brief(tmp_path: Path) -> None:
    backend = FakeBackend()
    launcher = PiLauncher(backend, command=sys.executable)
    paths = Paths(tmp_path / "project")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    brief = tmp_path / "brief.md"
    policy = ShipPolicy(mode="direct-pr", branch_prefix="feat/", pr_manual=True)
    launcher.launch(_task(id="feat-1", worktree=str(worktree)), paths=paths, brief_path=brief, policy=policy)
    text = brief.read_text(encoding="utf-8")
    assert "push feat/feat-1 and open a PR" in text
    assert "write the PR title and body yourself" in text
    assert "do not merge" in text


def test_launch_with_fake_pi_script_end_to_end_writes_done(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("CLK_PI_MODEL", raising=False)
    fake_pi = tmp_path / "fake-pi.py"
    fake_pi.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, sys\n"
        "d = pathlib.Path(os.environ['CLK_CREW_DIR'])\n"
        "d.mkdir(parents=True, exist_ok=True)\n"
        "(d / 'spawn.txt').write_text('\\n'.join(sys.argv[1:]))\n"
        "(d / 'DONE').write_text('ok')\n",
        encoding="utf-8",
    )
    fake_pi.chmod(fake_pi.stat().st_mode | stat.S_IEXEC)

    worktree = tmp_path / "wt"
    worktree.mkdir()
    runner = FakeRunner()
    backend = HeadlessBackend(runner=runner, log_dir=tmp_path / "logs")
    launcher = PiLauncher(backend, command=str(fake_pi), profiles=None)
    paths = Paths(tmp_path / "project")
    handle = launcher.launch(_task(worktree=str(worktree)), paths=paths)

    crew = paths.root / ".clk" / "state" / "crew" / "t1"
    deadline = time.time() + 5.0
    while not (crew / "DONE").exists() and time.time() < deadline:
        time.sleep(0.02)
    assert (crew / "DONE").read_text(encoding="utf-8") == "ok"
    assert (crew / "spawn.txt").read_text(encoding="utf-8") == ""
    assert handle.task_id == "t1"
    cmd, kwargs = runner.commands[-1]
    assert cmd == [str(fake_pi)]
    assert kwargs["cwd"] == str(worktree)
    for key in ("CLK_TASK_ID", "CLK_CREW_DIR", "CLK_BRIEF_PATH"):
        assert key in kwargs["env"]
    assert kwargs["env"]["CLK_TASK_ID"] == "t1"
    assert kwargs["env"]["CLK_CREW_DIR"] == str(crew)
    assert (tmp_path / "logs" / "t1.log").exists()
    backend.kill(handle)
    assert not backend.alive(handle)
