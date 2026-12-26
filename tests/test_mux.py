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
    runner = RecordingRunner({("tmux", "-V"): 0, ("tmux", "has-session"): 1})
    runner.stdout_by_prefix = {("tmux", "new-window", "-P", "-F", "#{window_id}"): "@42\n"}
    tmux = TmuxMux(runner=runner)
    assert tmux.available() is True
    handle = tmux.open_worker("w2", ["bash"], cwd=tmp_path)
    # The window id is the target; the session carries the project hash.
    assert handle.target == "@42"
    assert handle.extra["session"].startswith("clk-")
    tmux.send(handle, "echo hi")
    assert "out:tmux capture-pane" in tmux.read(handle)
    tmux.close(handle)
    sent = [c for c in tmux.runner.calls if c[:2] == ["tmux", "send-keys"]]
    assert any("-l" in c for c in sent), sent


def test_herdr_backend_fake_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = RecordingRunner({("herdr-fake", "--version"): 0})
    runner.stdout_by_prefix = {
        (
            "herdr-fake",
            "tab",
            "create",
        ): '{"id":"cli:tab:create","result":{"root_pane":{"pane_id":"pane-3"},'
        '"tab":{"tab_id":"tab-3"}}}\n',
        ("herdr-fake", "pane", "read"): "CODED abc1234\n",
    }
    mux = HerdrMux(binary="herdr-fake", runner=runner)
    assert mux.available() is True
    handle = mux.open_worker("w3", ["claude"], cwd=tmp_path)
    assert handle.target == "pane-3"
    mux.send(handle, "go")
    assert "CODED abc1234" in mux.read(handle)
    assert mux.is_idle(handle) is True
    mux.close(handle)
    # Every call goes through the configured binary, never a bare subcommand.
    assert all(c[0] == "herdr-fake" for c in runner.calls), runner.calls
    kinds = {" ".join(c[1:3]) for c in runner.calls}
    assert "pane send-text" in kinds
    assert "pane read" in kinds
    assert "agent wait" in kinds
    # The tab and pane ids from the output are what later calls name.
    assert any(c[1:4] == ["pane", "run", "pane-3"] for c in runner.calls), runner.calls
    assert any(c[1:4] == ["tab", "close", "tab-3"] for c in runner.calls), runner.calls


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


# --- C3: a per-project session and window ids, never a label target ---------


class RecordingRunner(FakeRunner):
    """Answers calls by command prefix; keyword values must be strings."""

    def __init__(self, results=None, stdout_by_prefix=None):
        super().__init__(results or {})
        self.stdout_by_prefix = dict(stdout_by_prefix or {})

    def run(self, cmd: List[str], **kwargs: Any) -> Any:
        self.calls.append(list(cmd))
        # The first two words name the tmux verb, which is what a canned result
        # keys on; an exact full-command entry wins when one is given.
        key = tuple(cmd)
        if key in self.results:
            rc = self.results[key]
        elif any(tuple(cmd[: len(key)]) == key for key in self.results):
            rc = next(
                value for key, value in self.results.items() if tuple(cmd[: len(key)]) == key
            )
        else:
            rc = self.results.get(cmd[0], 0)
        for prefix, out in self.stdout_by_prefix.items():
            if tuple(cmd[: len(prefix)]) == tuple(prefix):
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        return subprocess.CompletedProcess(cmd, rc, stdout=f"out:{' '.join(cmd[:2])}\n", stderr="")


def test_tmux_session_is_per_project_and_windows_use_ids(tmp_path: Path) -> None:
    """The session name carries the project hash; windows are addressed by @id."""
    runner = RecordingRunner({("tmux", "-V"): 0, ("tmux", "has-session"): 1})
    runner.stdout_by_prefix = {
        ("tmux", "new-window", "-P", "-F", "#{window_id}"): "@99\n",
        ("tmux", "capture-pane"): "CODED abc1234\n",
    }
    mux = TmuxMux(runner=runner)
    handle = mux.open_worker("w-claude", ["bash"], cwd=tmp_path)
    # The window id is kept, not the name.
    assert handle.target == "@99", handle
    new_session = [c for c in runner.calls if c[:2] == ["tmux", "new-session"]]
    assert new_session, runner.calls
    assert new_session[0][4].startswith("clk-"), new_session[0]
    new_window = [c for c in runner.calls if c[:2] == ["tmux", "new-window"]][0]
    assert "-P" in new_window and "-F" in new_window, new_window
    # Every later call names the window by its id.
    mux.send(handle, "go")
    mux.read(handle)
    mux.close(handle)
    # Every call that targets a window names it by its id, never by name.
    window_calls = [c for c in runner.calls if c[1] in {"send-keys", "capture-pane", "kill-window"}]
    targets = [c[c.index("-t") + 1] for c in window_calls if "-t" in c]
    assert targets and all(t == "@99" for t in targets), (targets, runner.calls)


def test_tmux_close_checks_the_return_code(tmp_path: Path) -> None:
    """A failed kill is reported, not swallowed."""
    runner = RecordingRunner({("tmux", "-V"): 0, ("tmux", "kill-window"): 1})
    mux = TmuxMux(runner=runner)
    handle = WorkerHandle(name="w", backend="tmux", target="@7")
    with pytest.raises(MuxError):
        mux.close(handle)


# --- C4: herdr ids come from the CLI output, never a label ------------------


def test_herdr_uses_tab_and_pane_ids_from_output(tmp_path: Path) -> None:
    runner = RecordingRunner({("herdr-fake", "--version"): 0})
    runner.stdout_by_prefix = {
        (
            "herdr-fake",
            "tab",
            "create",
        ): '{"id":"cli:tab:create","result":{"root_pane":{"pane_id":"pane-9"},'
        '"tab":{"tab_id":"tab-1"}}}\n',
        ("herdr-fake", "pane", "read"): "CODED abc1234\n",
    }
    mux = HerdrMux(binary="herdr-fake", runner=runner)
    handle = mux.open_worker("w-claude", ["claude"], cwd=tmp_path)
    assert handle.target == "pane-9", handle
    create = [c for c in runner.calls if c[1:3] == ["tab", "create"]][0]
    assert "--cwd" in create and "--label" in create and "--no-focus" in create, create
    run = [c for c in runner.calls if c[1:3] == ["pane", "run"]][0]
    assert run[3] == "pane-9", run
    mux.send(handle, "go")
    assert any(
        c[1:4] == ["pane", "send-text", "pane-9"] for c in runner.calls
    ), runner.calls
    mux.close(handle)
    close = [c for c in runner.calls if c[1:3] == ["tab", "close"]][0]
    assert close[3] == "tab-1", close


def test_herdr_close_reports_a_failure(tmp_path: Path) -> None:
    runner = RecordingRunner({("herdr-fake", "--version"): 0, ("herdr-fake", "tab", "close"): 1})
    mux = HerdrMux(binary="herdr-fake", runner=runner)
    handle = WorkerHandle(
        name="w", backend="herdr", target="pane-9", extra={"tab_id": "tab-1"}
    )
    with pytest.raises(MuxError):
        mux.close(handle)


def test_herdr_refuses_a_tab_create_without_an_id(tmp_path: Path) -> None:
    """A CLI answer with no pane id cannot start a worker, and says so."""
    runner = RecordingRunner({("herdr-fake", "--version"): 0})
    runner.stdout_by_prefix = {
        ("herdr-fake", "tab", "create"): '{"id":"cli:tab:create","result":{"type":"tab_created"}}\n',
    }
    mux = HerdrMux(binary="herdr-fake", runner=runner)
    with pytest.raises(MuxError):
        mux.open_worker("w-claude", ["claude"], cwd=tmp_path)


def test_herdr_reads_the_nested_result_ids(tmp_path: Path) -> None:
    """The live CLI nests the ids under result.root_pane and result.tab."""
    from clk_harness.team.mux_herdr import _ids_from

    nested = (
        '{"id":"cli:tab:create","result":{"root_pane":{"pane_id":"w2:p15"},'
        '"tab":{"tab_id":"w2:tN"}}}'
    )
    assert _ids_from(nested) == {"pane_id": "w2:p15", "tab_id": "w2:tN"}
