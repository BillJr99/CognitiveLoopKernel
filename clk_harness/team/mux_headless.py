"""Headless backend: a detached subprocess with a log file.

Always available, so it is the last resort in ``auto`` and the default for CI
and containers. Output goes to a log file; input is written straight to the
process's stdin.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ..log import get_logger
from .mux import MuxError, WorkerHandle

logger = get_logger(__name__)

#: Output lines kept by :meth:`HeadlessMux.read`.
TAIL_LINES = 200

#: Seconds to wait after SIGTERM before SIGKILL.
KILL_GRACE_S = 5.0


class _Runner:
    """Subprocess calls, injectable so tests never shell out."""

    def popen(self, cmd: List[str], **kwargs: Any) -> Any:
        return subprocess.Popen(cmd, **kwargs)

    def run(self, cmd: List[str], **kwargs: Any) -> Any:
        return subprocess.run(cmd, **kwargs)


DEFAULT_RUNNER = _Runner()


class HeadlessMux:
    """One subprocess per worker, logged to ``log_dir``."""

    kind = "headless"

    def __init__(self, log_dir: Optional[Path] = None, runner: Optional[_Runner] = None) -> None:
        self.runner = runner or DEFAULT_RUNNER
        self.log_dir = Path(log_dir) if log_dir else Path.cwd() / ".clk" / "workers"
        self._procs: Dict[int, Any] = {}

    def available(self) -> bool:
        return True

    def open_worker(self, name: str, command: Sequence[str], cwd: Path) -> WorkerHandle:
        from .launch import authorize_launch

        refusal = authorize_launch(command, cwd=Path(cwd))
        if refusal:
            raise MuxError(f"worker {name} refused: {refusal}")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log = self.log_dir / f"{name}.log"
        try:
            with log.open("w", encoding="utf-8") as out:
                proc = self.runner.popen(
                    list(command),
                    cwd=str(cwd),
                    stdin=subprocess.PIPE,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    text=True,
                )
        except OSError as exc:
            raise MuxError(f"headless spawn of {name} failed: {exc}") from exc
        self._procs[proc.pid] = proc
        logger.info("mux: headless opened %s pid=%d", name, proc.pid)
        return WorkerHandle(name=name, backend=self.kind, pid=proc.pid, log=log)

    def send(self, handle: WorkerHandle, text: str) -> None:
        proc = self._procs.get(handle.pid or -1)
        if proc is None or getattr(proc, "stdin", None) is None:
            raise MuxError(f"worker {handle.name} is detached; cannot send")
        try:
            proc.stdin.write(text)
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise MuxError(f"send to {handle.name} failed: {exc}") from exc

    def read(self, handle: WorkerHandle, lines: int = TAIL_LINES) -> str:
        if not handle.log:
            return ""
        try:
            body = handle.log.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            raise MuxError(f"read of {handle.log} failed: {exc}") from exc
        return "\n".join(body[-int(lines):])

    def is_idle(self, handle: WorkerHandle) -> bool:
        """Idle when the process has no unread output and has not exited."""
        proc = self._procs.get(handle.pid or -1)
        if proc is None:
            return True
        if proc.poll() is not None:
            return True
        return self._unread(handle) == ""

    def close(self, handle: WorkerHandle) -> None:
        proc = self._procs.pop(handle.pid or -1, None)
        if proc is None:
            return
        stdin = getattr(proc, "stdin", None)
        if stdin is not None:
            with contextlib.suppress(OSError, ValueError):
                stdin.close()
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        try:
            proc.wait(timeout=KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        logger.info("mux: headless closed %s", handle.name)

    def _unread(self, handle: WorkerHandle) -> str:
        pos = handle.extra.get("offset", 0)
        if not handle.log:
            return ""
        try:
            text = handle.log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        fresh = text[pos:]
        handle.extra["offset"] = len(text)
        return fresh
