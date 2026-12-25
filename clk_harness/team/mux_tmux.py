"""tmux backend: one window per worker in a ``clk-team`` session."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, List, Optional, Sequence

from ..log import get_logger
from .mux import MuxError, WorkerHandle

logger = get_logger(__name__)

#: Output lines kept by :meth:`TmuxMux.read`.
TAIL_LINES = 200


class _Runner:
    """Subprocess calls, injectable so tests never shell out."""

    def run(self, cmd: List[str], **kwargs: Any) -> Any:
        return subprocess.run(cmd, **kwargs)


DEFAULT_RUNNER = _Runner()


class TmuxMux:
    """One tmux window per worker."""

    kind = "tmux"

    def __init__(self, session: str = "clk-team", runner: Optional[_Runner] = None) -> None:
        self.runner = runner or DEFAULT_RUNNER
        self.session = session

    def available(self) -> bool:
        try:
            result = self.runner.run(["tmux", "-V"], capture_output=True, text=True)
        except OSError:
            return False
        return result.returncode == 0

    def _target(self, name: str) -> str:
        return f"{self.session}:{name}"

    def open_worker(self, name: str, command: Sequence[str], cwd: Path) -> WorkerHandle:
        from .launch import authorize_launch

        refusal = authorize_launch(command, cwd=Path(cwd))
        if refusal:
            raise MuxError(f"worker {name} refused: {refusal}")
        try:
            session = self.runner.run(
                ["tmux", "has-session", "-t", self.session], capture_output=True, text=True
            )
            if session.returncode != 0:
                self.runner.run(
                    ["tmux", "new-session", "-d", "-s", self.session, "-c", str(cwd)],
                    capture_output=True, text=True, check=True,
                )
            self.runner.run(
                ["tmux", "new-window", "-t", self.session, "-n", name, "-c", str(cwd), *command],
                capture_output=True, text=True, check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise MuxError(f"tmux spawn of {name} failed: {exc}") from exc
        logger.info("mux: tmux opened %s in %s", name, self.session)
        return WorkerHandle(name=name, backend=self.kind, target=self._target(name))

    def send(self, handle: WorkerHandle, text: str) -> None:
        if not handle.target:
            raise MuxError(f"worker {handle.name} has no window")
        try:
            # Literal first, so the pane receives the text as written.
            self.runner.run(
                ["tmux", "send-keys", "-t", handle.target, "-l", "--", text],
                capture_output=True, text=True, check=True,
            )
            self.runner.run(
                ["tmux", "send-keys", "-t", handle.target, "Enter"],
                capture_output=True, text=True, check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise MuxError(f"send to {handle.name} failed: {exc}") from exc

    def read(self, handle: WorkerHandle, lines: int = TAIL_LINES) -> str:
        if not handle.target:
            return ""
        try:
            result = self.runner.run(
                ["tmux", "capture-pane", "-p", "-S", f"-{int(lines)}", "-t", handle.target],
                capture_output=True, text=True,
            )
        except OSError as exc:
            raise MuxError(f"read of {handle.name} failed: {exc}") from exc
        return result.stdout if result.returncode == 0 else ""

    def is_idle(self, handle: WorkerHandle) -> bool:
        if not handle.target:
            return True
        try:
            result = self.runner.run(
                ["tmux", "list-panes", "-t", handle.target], capture_output=True, text=True
            )
        except OSError:
            return False
        return result.returncode == 0

    def close(self, handle: WorkerHandle) -> None:
        if not handle.target:
            return
        try:
            self.runner.run(
                ["tmux", "kill-window", "-t", handle.target], capture_output=True, text=True
            )
        except OSError as exc:
            raise MuxError(f"close of {handle.name} failed: {exc}") from exc
        logger.info("mux: tmux closed %s", handle.name)
