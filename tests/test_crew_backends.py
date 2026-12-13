"""Tests for the crew endpoint backends (clk_harness.orchestration.crew.backends)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from clk_harness.orchestration.crew.backends import (
    BackendHandle,
    HeadlessBackend,
    HerdrBackend,
    TmuxBackend,
    select_backend,
)


class FakeCompleted:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.args = []


class FakeStdin:
    def __init__(self):
        self.written = ""

    def write(self, text):
        self.written += text

    def flush(self):
        pass


class FakePopen:
    _next_pid = 9000

    def __init__(self, cmd, cwd=None, env=None):
        self.cmd = cmd
        self.cwd = cwd
        self.env = env
        FakePopen._next_pid += 1
        self.pid = FakePopen._next_pid
        self.stdin = FakeStdin()
        self._alive = True

    def poll(self):
        return None if self._alive else 0


class FakeRunner:
    """Records subprocess calls; never shells out."""

    def __init__(self, run_map=None):
        self.calls = []
        self.run_map = run_map or {}
        self.popens = []

    def run(self, cmd, **kwargs):
        self.calls.append(("run", list(cmd)))
        key = tuple(cmd)
        if key in self.run_map:
            rc, out, err = self.run_map[key]
            return FakeCompleted(rc, out, err)
        return FakeCompleted(0, "", "")

    def popen(self, cmd, **kwargs):
        self.calls.append(("popen", list(cmd)))
        proc = FakePopen(cmd, kwargs.get("cwd"), kwargs.get("env"))
        self.popens.append(proc)
        return proc


def test_select_falls_back_to_headless_when_tmux_missing() -> None:
    runner = FakeRunner({("tmux", "-V"): (1, "", "not found")})
    backend = select_backend({"backend": "auto"}, runner=runner)
    assert isinstance(backend, HeadlessBackend)


def test_select_tmux_when_available_and_configured() -> None:
    runner = FakeRunner({("tmux", "-V"): (0, "tmux 3.4\n", "")})
    backend = select_backend({"backend": "tmux", "project": "demo"}, runner=runner)
    assert isinstance(backend, TmuxBackend)


def test_tmux_spawn_builds_new_window_command(tmp_path: Path) -> None:
    runner = FakeRunner()
    backend = TmuxBackend(session="clk-demo", runner=runner)
    handle = backend.spawn("t1", ["make", "test"], tmp_path, {"FOO": "bar"})
    assert isinstance(handle, BackendHandle)
    assert handle.target == "clk-demo:t1"
    kinds = [c[0] for c in runner.calls]
    assert kinds[0] == "run"
    new_window = [c for c in runner.calls if c[1][:2] == ["tmux", "new-window"]]
    assert len(new_window) == 1
    cmd = new_window[0][1]
    assert cmd[:7] == ["tmux", "new-window", "-t", "clk-demo", "-n", "t1", "-c"]
    assert cmd[-4:] == ["env", "FOO=bar", "make", "test"]


def test_headless_spawn_alive_kill(tmp_path: Path) -> None:
    backend = HeadlessBackend(log_dir=tmp_path)
    prog = "import sys; sys.stdout.write('ready\\n'); sys.stdout.flush(); sys.stdin.readline()"
    handle = backend.spawn("t1", [sys.executable, "-c", prog], tmp_path, {})
    assert backend.alive(handle) is True
    assert (tmp_path / "t1.log").is_file()
    backend.kill(handle)
    import time

    deadline = time.time() + 10
    while backend.alive(handle) and time.time() < deadline:
        time.sleep(0.1)
    assert backend.alive(handle) is False


def test_headless_send_text_and_capture_tail(tmp_path: Path) -> None:
    backend = HeadlessBackend(log_dir=tmp_path)
    prog = "import sys; sys.stdout.write('go:' + sys.stdin.readline()); sys.stdout.flush()"
    handle = backend.spawn("t1", [sys.executable, "-c", prog], tmp_path, {})
    backend.send_text(handle, "hello\n")
    import time

    deadline = time.time() + 10
    tail = ""
    while "go:hello" not in tail and time.time() < deadline:
        time.sleep(0.1)
        tail = backend.capture_tail(handle)
    assert "go:hello" in tail
    backend.kill(handle)


def test_herdr_adapter_command_shape() -> None:
    runner = FakeRunner()
    backend = HerdrBackend(runner=runner)
    assert backend.available() is True
    handle = backend.spawn("t1", ["make", "test"], Path("/work"), {})
    assert handle.target == "t1"
    backend.send_text(handle, "continue")
    backend.capture_tail(handle)
    backend.kill(handle)
    assert backend.alive(handle) is True
    shapes = [c[1] for c in runner.calls]
    assert ["herdr", "--version"] in shapes
    assert ["herdr", "run", "t1", "--", "make", "test"] in shapes
    assert ["herdr", "send", "t1", "continue"] in shapes
    assert ["herdr", "log", "t1"] in shapes
    assert ["herdr", "kill", "t1"] in shapes
    assert ["herdr", "status", "t1"] in shapes
