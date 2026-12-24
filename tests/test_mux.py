"""Multiplexer backends: protocol shape, auto order, and each backend."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from clk_harness.team.mux import AUTO_ORDER, MuxError, WorkerHandle, select_mux
from clk_harness.team.mux_headless import HeadlessMux
from clk_harness.team.mux_herdr import HerdrMux
from clk_harness.team.mux_tmux import TmuxMux


class FakeRunner:
    """Records commands and returns canned results."""

    def __init__(self, results: Dict[str, int] | None = None) -> None:
        self.calls: List[List[str]] = []
        self.results = results or {}

    def run(self, cmd: List[str], **kwargs: Any) -> Any:
        self.calls.append(list(cmd))
        rc = self.results.get(tuple(cmd), self.results.get(cmd[0], 0))
        tail = " ".join(cmd[:2])
        return subprocess.CompletedProcess(cmd, rc, stdout=f"out:{tail}\n", stderr="")

    def popen(self, cmd: List[str], **kwargs: Any) -> Any:
        raise AssertionError("headless uses popen; this fake only records run()")


def test_headless_roundtrip(tmp_path: Path) -> None:
    mux = HeadlessMux(log_dir=tmp_path / "logs")
    handle = mux.open_worker(
        "w1", [sys.executable, "-u", "-c", "print('hi'); import sys; print(sys.stdin.read(), end='')"],
        cwd=tmp_path,
    )
    assert handle.backend == "headless"
    mux.send(handle, "hello\n")
    # Read while the child is still alive; close flushes and reaps it.
    body = ""
    for _ in range(100):
        body = mux.read(handle)
        if "hi" in body:
            break
        time.sleep(0.02)
    mux.close(handle)
    assert "hi" in body or "hi" in mux.read(handle)


def test_backend_auto_order() -> None:
    """``auto`` skips an unavailable herdr and falls through to tmux."""
    from clk_harness.team.mux_herdr import HerdrMux

    class AbsentHerdr(HerdrMux):
        def __init__(self) -> None:
            super().__init__(binary="herdr-absent", runner=FakeRunner({("herdr-absent", "--version"): 1}))

    class PresentTmux(TmuxMux):
        def __init__(self) -> None:
            super().__init__(runner=FakeRunner({("tmux", "-V"): 0}))

    builders = {"herdr": AbsentHerdr, "tmux": PresentTmux}
    chosen = select_mux("auto", builders=builders)
    assert isinstance(chosen, PresentTmux)

    # With nothing available the call fails rather than silently swapping.
    with pytest.raises(MuxError):
        select_mux("auto", builders={"herdr": AbsentHerdr})

    # Every explicit preference builds that backend by name, even if absent.
    assert isinstance(select_mux("headless"), HeadlessMux)
    assert isinstance(select_mux("tmux"), TmuxMux)
    with pytest.raises(MuxError):
        select_mux("nope")


def test_auto_order_constant() -> None:
    assert AUTO_ORDER == ["herdr", "tmux", "headless"]


def test_tmux_backend(tmp_path: Path) -> None:
    tmux = TmuxMux(runner=FakeRunner({("tmux", "-V"): 0}))
    assert tmux.available() is True
    handle = tmux.open_worker("w2", ["bash"], cwd=tmp_path)
    assert handle.target == "clk-team:w2"
    tmux.send(handle, "echo hi")
    assert "out:tmux capture-pane" in tmux.read(handle)
    tmux.close(handle)
    sent = [c for c in tmux.runner.calls if c[:2] == ["tmux", "send-keys"]]
    assert any("-l" in c for c in sent), sent


def test_herdr_backend_fake_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = FakeRunner({("herdr-fake", "--version"): 0})
    mux = HerdrMux(binary="herdr-fake", runner=runner)
    assert mux.available() is True
    handle = mux.open_worker("w3", ["claude"], cwd=tmp_path)
    assert handle.target == "w3"
    mux.send(handle, "go")
    assert "out:herdr-fake pane" in mux.read(handle)
    assert mux.is_idle(handle) is True
    mux.close(handle)
    # Every call goes through the configured binary, never a bare subcommand.
    assert all(c[0] == "herdr-fake" for c in runner.calls), runner.calls
    kinds = {" ".join(c[1:3]) for c in runner.calls}
    assert "pane send-text" in kinds
    assert "pane read" in kinds
    assert "agent wait" in kinds
    assert "tab close" in kinds


def test_missing_binary_is_unavailable() -> None:
    # An OSError path: a runner whose command does not exist.
    class Boom:
        def run(self, cmd: List[str], **kwargs: Any) -> Any:
            raise FileNotFoundError(cmd)

    assert HerdrMux(runner=Boom()).available() is False


def test_handle_shape() -> None:
    handle = WorkerHandle(name="w", backend="headless", pid=3, log=Path("/tmp/x"))
    assert handle.name == "w"
    assert handle.pid == 3
