"""Tests for the pi crewmate launcher (s07)."""

from __future__ import annotations

import os
import stat
import subprocess
import time
from pathlib import Path

from clk_harness.config import Paths
from clk_harness.orchestration.crew.backends import HeadlessBackend
from clk_harness.orchestration.crew.launchers import PiLauncher, build_brief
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
    launcher = PiLauncher(backend, command="pi", profiles={"deep": "llmproxy/deep"})
    cmd = launcher.command_for(_task())
    assert cmd[0] == "pi"
    assert cmd[1:3] == ["--model", "llmproxy/deep"]


def test_brief_contains_marker_paths_and_objective(tmp_path: Path) -> None:
    brief = build_brief(_task(id="marker-task", title="Make the detector pass"))
    assert "Make the detector pass" in brief
    assert ".clk/state/crew/marker-task/" in brief
    assert "DONE" in brief
    assert "BLOCKED" in brief

    target = tmp_path / "brief.md"
    target.write_text(brief, encoding="utf-8")
    assert target.read_text(encoding="utf-8") == brief


def test_launch_with_fake_pi_script_end_to_end_writes_done(tmp_path: Path) -> None:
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
    backend = HeadlessBackend(runner=runner)
    launcher = PiLauncher(backend, command=str(fake_pi), profiles=None)
    paths = Paths(tmp_path / "project")
    handle = launcher.launch(_task(worktree=str(worktree)), paths=paths)

    crew = paths.root / ".clk" / "state" / "crew" / "t1"
    deadline = time.time() + 5.0
    while not (crew / "DONE").exists() and time.time() < deadline:
        time.sleep(0.02)
    assert (crew / "DONE").read_text(encoding="utf-8") == "ok"
    assert "--model" in (crew / "spawn.txt").read_text(encoding="utf-8").splitlines()
    assert handle.task_id == "t1"
    cmd, kwargs = runner.commands[-1]
    assert cmd == [str(fake_pi), "--model", "llmproxy/flagship__free"]
    assert kwargs["cwd"] == str(worktree)
    assert kwargs["env"]["CLK_TASK_ID"] == "t1"
    assert kwargs["env"]["CLK_CREW_DIR"] == str(crew)
