"""tmux backend: one window per worker, addressed by its own window id.

The session name carries a short hash of the project root, so two projects
never share it. Windows are targeted by ``@id``, never by name, because
``-t name`` also matches by prefix and could reach another project's
window that starts with the same letters.
"""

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


def session_for(cwd: Path) -> str:
    """A stable, project-specific tmux session name.

    The root path is hashed so two checkouts of one project share a session,
    while two different projects cannot.
    """
    import hashlib

    digest = hashlib.sha256(str(Path(cwd).resolve()).encode("utf-8")).hexdigest()[:10]
    return f"clk-{digest}"


class TmuxMux:
    """One tmux window per worker, named by its window id."""

    kind = "tmux"

    def __init__(self, session: Optional[str] = None, runner: Optional[_Runner] = None) -> None:
        self.runner = runner or DEFAULT_RUNNER
        # A fixed default only serves a caller that never opens a worker; each
        # open takes the project's own session name instead.
        self.session = session or "clk-team"

    def available(self) -> bool:
        try:
            result = self.runner.run(["tmux", "-V"], capture_output=True, text=True)
        except OSError:
            return False
        return result.returncode == 0

    def _session_for(self, cwd: Path) -> str:
        return self.session if self.session != "clk-team" else session_for(cwd)

    def open_worker(self, name: str, command: Sequence[str], cwd: Path) -> WorkerHandle:
        from .launch import authorize_launch

        refusal = authorize_launch(command, cwd=Path(cwd))
        if refusal:
            raise MuxError(f"worker {name} refused: {refusal}")
        session = self._session_for(Path(cwd))
        try:
            exists = self.runner.run(
                ["tmux", "has-session", "-t", session], capture_output=True, text=True
            )
            if exists.returncode != 0:
                self.runner.run(
                    ["tmux", "new-session", "-d", "-s", session, "-c", str(cwd)],
                    capture_output=True, text=True, check=True,
                )
            # The window id comes back on stdout; it is the only handle used
            # afterwards, so a name shared with another project cannot be hit.
            created = self.runner.run(
                [
                    "tmux", "new-window", "-P", "-F", "#{window_id}",
                    "-t", session, "-n", name, "-c", str(cwd), *command,
                ],
                capture_output=True, text=True, check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise MuxError(f"tmux spawn of {name} failed: {exc}") from exc
        target = (created.stdout or "").strip()
        if not target:
            raise MuxError(f"tmux spawn of {name} returned no window id")
        logger.info("mux: tmux opened %s at %s", name, target)
        return WorkerHandle(name=name, backend=self.kind, target=target, extra={"session": session})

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
            result = self.runner.run(
                ["tmux", "kill-window", "-t", handle.target], capture_output=True, text=True
            )
        except OSError as exc:
            raise MuxError(f"close of {handle.name} failed: {exc}") from exc
        if result.returncode != 0:
            raise MuxError(
                f"close of {handle.name} failed: {(result.stderr or '').strip() or result.returncode}"
            )
        logger.info("mux: tmux closed %s", handle.name)
