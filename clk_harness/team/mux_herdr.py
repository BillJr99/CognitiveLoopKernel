"""herdr backend: an installed ``herdr`` CLI, nothing bundled.

The adapter calls only the documented subcommands (``tab create|list|close``,
``pane run|send-text|read|wait-output``, ``agent prompt|wait|list``). When the
CLI is absent the caller falls back to tmux; this module never installs or
bundles it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, List, Optional, Sequence

from ..log import get_logger
from .mux import MuxError, WorkerHandle

logger = get_logger(__name__)

#: Output lines kept by :meth:`HerdrMux.read`.
TAIL_LINES = 200


class _Runner:
    """Subprocess calls, injectable so tests can drive a fake CLI."""

    def run(self, cmd: List[str], **kwargs: Any) -> Any:
        return subprocess.run(cmd, **kwargs)


DEFAULT_RUNNER = _Runner()


class HerdrMux:
    """One herdr pane per worker."""

    kind = "herdr"

    def __init__(self, binary: str = "herdr", runner: Optional[_Runner] = None) -> None:
        self.binary = binary
        self.runner = runner or DEFAULT_RUNNER

    def available(self) -> bool:
        try:
            result = self.runner.run([self.binary, "--version"], capture_output=True, text=True)
        except OSError:
            return False
        return result.returncode == 0

    def _cmd(self, *args: str) -> List[str]:
        """A herdr invocation, always through the configured binary."""
        return [self.binary, *args]

    def open_worker(self, name: str, command: Sequence[str], cwd: Path) -> WorkerHandle:
        from .launch import authorize_launch

        refusal = authorize_launch(command, cwd=Path(cwd))
        if refusal:
            raise MuxError(f"worker {name} refused: {refusal}")
        try:
            self.runner.run(
                self._cmd("tab", "create", name, "--cwd", str(cwd)),
                capture_output=True, text=True, check=True,
            )
            self.runner.run(
                self._cmd("pane", "run", name, "--", *command),
                capture_output=True, text=True, check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise MuxError(f"herdr spawn of {name} failed: {exc}") from exc
        logger.info("mux: herdr opened %s", name)
        return WorkerHandle(name=name, backend=self.kind, target=name)

    def send(self, handle: WorkerHandle, text: str) -> None:
        try:
            self.runner.run(
                self._cmd("pane", "send-text", handle.target or handle.name, text),
                capture_output=True, text=True, check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise MuxError(f"send to {handle.name} failed: {exc}") from exc

    def read(self, handle: WorkerHandle, lines: int = TAIL_LINES) -> str:
        try:
            result = self.runner.run(
                self._cmd("pane", "read", handle.target or handle.name, "--lines", str(int(lines))),
                capture_output=True, text=True,
            )
        except OSError as exc:
            raise MuxError(f"read of {handle.name} failed: {exc}") from exc
        return result.stdout if result.returncode == 0 else ""

    def is_idle(self, handle: WorkerHandle) -> bool:
        """Idle when the agent reports no pending prompt."""
        try:
            result = self.runner.run(
                self._cmd("agent", "wait", handle.target or handle.name, "--idle"),
                capture_output=True, text=True,
            )
        except OSError:
            return False
        return result.returncode == 0

    def close(self, handle: WorkerHandle) -> None:
        try:
            self.runner.run(
                self._cmd("tab", "close", handle.target or handle.name),
                capture_output=True, text=True,
            )
        except OSError as exc:
            raise MuxError(f"close of {handle.name} failed: {exc}") from exc
        logger.info("mux: herdr closed %s", handle.name)
