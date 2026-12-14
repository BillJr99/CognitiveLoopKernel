"""Tests for the crew endpoint backends (clk_harness.orchestration.crew.backends)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from clk_harness.orchestration.crew.backends import (
    BackendError,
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
        self.closed = False

    def write(self, text):
        self.written += text

    def flush(self):
        pass

    def close(self):
        self.closed = True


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
        self.wait_calls = []

    def poll(self):
        return None if self._alive else 0

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        self._alive = False
        return 0


class StubbornPopen(FakePopen):
    """Ignores the first wait (SIGTERM), dies on the second (SIGKILL)."""

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        if len(self.wait_calls) == 1:
            raise subprocess.TimeoutExpired(cmd=self.cmd, timeout=timeout)
        self._alive = False
        return 0


class FakeRunner:
    """Records subprocess calls; never shells out."""

    def __init__(self, run_map=None, popen_cls=None):
        self.calls = []
        self.run_map = run_map or {}
        self.popens = []
        self.popen_cls = popen_cls or FakePopen

    def run(self, cmd, **kwargs):
        self.calls.append(("run", list(cmd)))
        key = tuple(cmd)
        if key in self.run_map:
            rc, out, err = self.run_map[key]
            return FakeCompleted(rc, out, err)
        return FakeCompleted(0, "", "")

    def popen(self, cmd, **kwargs):
        self.calls.append(("popen", list(cmd)))
        proc = self.popen_cls(cmd, kwargs.get("cwd"), kwargs.get("env"))
        self.popens.append(proc)
        return proc


class DiesEventuallyPopen(FakePopen):
    """wait() times out twice (TERM then KILL grace), then reaps."""

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        if len(self.wait_calls) < 3:
            raise subprocess.TimeoutExpired(cmd=self.cmd, timeout=timeout)
        self._alive = False
        return 0


class FailingRunner(FakeRunner):
    """Every run() raises CalledProcessError, like check=True on failure."""

    def run(self, cmd, **kwargs):
        self.calls.append(("run", list(cmd)))
        raise subprocess.CalledProcessError(1, list(cmd))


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


def test_headless_kill_reaps_closes_stdin_and_pops(tmp_path: Path) -> None:
    FakePopen._next_pid = 2**30  # no such pid: the ps fallback must agree
    ps_probe = ("ps", "-p", str(2**30 + 1))
    runner = FakeRunner(run_map={ps_probe: (1, "", "")})
    backend = HeadlessBackend(log_dir=tmp_path, runner=runner)
    handle = backend.spawn("t1", ["sleep", "60"], tmp_path, {})
    proc = runner.popens[0]
    backend.kill(handle)
    assert proc.wait_calls, "kill must reap the child with wait()"
    assert proc.stdin.closed is True
    assert handle.pid not in backend._procs
    assert backend.alive(handle) is False


def test_headless_kill_escalates_to_sigkill(tmp_path: Path, monkeypatch) -> None:
    signals = []
    monkeypatch.setattr(os, "getpgid", lambda pid: 4242)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append(sig))
    runner = FakeRunner(popen_cls=StubbornPopen)
    backend = HeadlessBackend(log_dir=tmp_path, runner=runner)
    handle = backend.spawn("t1", ["sleep", "60"], tmp_path, {})
    proc = runner.popens[0]
    backend.kill(handle)
    assert signals == [signal.SIGTERM, signal.SIGKILL]
    assert len(proc.wait_calls) == 2
    assert handle.pid not in backend._procs


def test_tmux_spawn_and_send_wrap_called_process_error(tmp_path: Path) -> None:
    backend = TmuxBackend(session="clk-demo", runner=FailingRunner())
    with pytest.raises(BackendError):
        backend.spawn("t1", ["make", "test"], tmp_path, {})
    handle = BackendHandle(kind="tmux", task_id="t1", target="clk-demo:t1")
    with pytest.raises(BackendError):
        backend.send_text(handle, "hi")


def test_herdr_spawn_and_send_wrap_called_process_error() -> None:
    backend = HerdrBackend(runner=FailingRunner())
    with pytest.raises(BackendError):
        backend.spawn("t1", ["make", "test"], Path("/work"), {})
    handle = BackendHandle(kind="herdr", task_id="t1", target="t1")
    with pytest.raises(BackendError):
        backend.send_text(handle, "hi")


def test_tmux_send_text_is_literal_then_enter() -> None:
    runner = FakeRunner()
    backend = TmuxBackend(session="clk-demo", runner=runner)
    backend.send_text(
        BackendHandle(kind="tmux", task_id="t1", target="clk-demo:t1"), "-n"
    )
    sends = [c[1] for c in runner.calls if c[1][:2] == ["tmux", "send-keys"]]
    assert sends[0] == ["tmux", "send-keys", "-t", "clk-demo:t1", "-l", "--", "-n"]
    assert sends[1] == ["tmux", "send-keys", "-t", "clk-demo:t1", "Enter"]


def test_headless_kill_double_timeout_raises_and_retains(tmp_path: Path, monkeypatch) -> None:
    signals = []
    monkeypatch.setattr(os, "getpgid", lambda pid: 4242)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append(sig))
    runner = FakeRunner(popen_cls=DiesEventuallyPopen)
    backend = HeadlessBackend(log_dir=tmp_path, runner=runner)
    handle = backend.spawn("t1", ["sleep", "60"], tmp_path, {})
    with pytest.raises(BackendError):
        backend.kill(handle)
    assert signals == [signal.SIGTERM, signal.SIGKILL]
    assert handle.pid in backend._procs  # handle retained for a later retry
    backend.kill(handle)  # retry reaps it
    assert handle.pid not in backend._procs


def test_headless_spawn_rejects_escaping_task_id(tmp_path: Path) -> None:
    backend = HeadlessBackend(log_dir=tmp_path, runner=FakeRunner())
    with pytest.raises(BackendError):
        backend.spawn("../evil", ["true"], tmp_path, {})
    assert not (tmp_path.parent / "evil.log").exists()
