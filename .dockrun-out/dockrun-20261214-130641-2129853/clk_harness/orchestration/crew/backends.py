"""Endpoint backends that run crew tasks.

A :class:`Backend` spawns one task process, checks it, talks to it and
kills it. :class:`HeadlessBackend` runs a subprocess in its own process
group with a log file and is always available. :class:`TmuxBackend` runs
one tmux window per task in a ``clk-<project>`` session. :class:`HerdrBackend`
is a thin optional adapter over a ``herdr`` CLI with a fixed subcommand
surface (``--version``, ``run``, ``send``, ``log``, ``status``, ``kill``).
Every subprocess call goes through one injectable runner, so tests use a
fake and only one test spawns a real process.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from ...log import get_logger

logger = get_logger(__name__)

#: Log lines kept by a tail read.
TAIL_LINES = 50

#: Seconds to wait for SIGTERM before escalating to SIGKILL in kill().
KILL_GRACE_S = 5.0


def _safe_task_id(task_id: str) -> bool:
    """Whether ``task_id`` is safe to use as a log file stem."""
    if not isinstance(task_id, str) or not task_id:
        return False
    return (
        Path(task_id).name == task_id
        and "/" not in task_id
        and "\\" not in task_id
        and "\x00" not in task_id
    )


class BackendError(Exception):
    """A backend operation failed."""


@dataclass
class BackendHandle:
    """An opaque reference to a spawned task, safe to pass around."""

    kind: str
    task_id: str
    pid: Optional[int] = None
    log: Optional[Path] = None
    target: Optional[str] = None


class Runner:
    """Subprocess calls, injectable so tests never shell out."""

    def popen(self, cmd: List[str], **kwargs: Any) -> Any:
        """Start a process like :func:`subprocess.Popen`."""
        return subprocess.Popen(cmd, **kwargs)

    def run(self, cmd: List[str], **kwargs: Any) -> Any:
        """Run a command to completion like :func:`subprocess.run`."""
        return subprocess.run(cmd, **kwargs)


DEFAULT_RUNNER = Runner()


class Backend:
    """One way to run a crew task. All methods raise :class:`BackendError` on failure."""

    kind = "base"

    def available(self) -> bool:
        """Whether this backend can run here."""
        raise NotImplementedError

    def spawn(
        self,
        task_id: str,
        cmd: List[str],
        cwd: Path | str,
        env: Optional[Dict[str, str]] = None,
    ) -> BackendHandle:
        """Start ``cmd`` for a task and return its handle."""
        raise NotImplementedError

    def alive(self, handle: BackendHandle) -> bool:
        """Whether the task process is still running."""
        raise NotImplementedError

    def send_text(self, handle: BackendHandle, text: str) -> None:
        """Type text into the task process."""
        raise NotImplementedError

    def capture_tail(self, handle: BackendHandle) -> str:
        """The recent output of the task process."""
        raise NotImplementedError

    def kill(self, handle: BackendHandle) -> None:
        """Stop the task process. Killing a dead task succeeds."""
        raise NotImplementedError


class HeadlessBackend(Backend):
    """A detached subprocess in its own process group, logging to a file."""

    kind = "headless"

    def __init__(self, log_dir: Optional[Path | str] = None, runner: Optional[Runner] = None) -> None:
        self.runner = runner or DEFAULT_RUNNER
        self.log_dir = Path(log_dir) if log_dir is not None else Path(tempfile.mkdtemp(prefix="clk-headless-"))
        self._procs: Dict[int, Any] = {}

    def available(self) -> bool:
        return True

    def spawn(
        self,
        task_id: str,
        cmd: List[str],
        cwd: Path | str,
        env: Optional[Dict[str, str]] = None,
    ) -> BackendHandle:
        if not _safe_task_id(task_id):
            raise BackendError(f"headless: refusing unsafe task_id {task_id!r}")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log = self.log_dir / f"{task_id}.log"
        merged = dict(os.environ)
        if env:
            merged.update(env)
        try:
            with log.open("w", encoding="utf-8") as out:
                proc = self.runner.popen(
                    list(cmd),
                    cwd=str(cwd),
                    env=merged,
                    stdin=subprocess.PIPE,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    text=True,
                )
        except OSError as exc:
            raise BackendError(f"headless spawn failed: {exc}") from exc
        self._procs[proc.pid] = proc
        logger.info("crew: headless spawned %s pid=%d", task_id, proc.pid)
        return BackendHandle(kind=self.kind, task_id=task_id, pid=proc.pid, log=log)

    def _proc(self, handle: BackendHandle) -> Optional[Any]:
        if handle.pid is None:
            return None
        return self._procs.get(handle.pid)

    def alive(self, handle: BackendHandle) -> bool:
        proc = self._proc(handle)
        if proc is not None:
            return proc.poll() is None
        if handle.pid is None:
            return False
        try:
            result = self.runner.run(["ps", "-p", str(handle.pid)], capture_output=True, text=True)
        except OSError:
            return self._pid_alive(handle.pid)
        if result.returncode == 0:
            return True
        return self._pid_alive(handle.pid)

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def send_text(self, handle: BackendHandle, text: str) -> None:
        proc = self._proc(handle)
        if proc is None or getattr(proc, "stdin", None) is None:
            raise BackendError(f"headless task {handle.task_id} is detached; cannot send text")
        try:
            proc.stdin.write(text)
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise BackendError(f"headless send to {handle.task_id} failed: {exc}") from exc

    def capture_tail(self, handle: BackendHandle) -> str:
        if handle.log is None or not handle.log.is_file():
            return ""
        try:
            lines = handle.log.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            raise BackendError(f"headless read of {handle.log} failed: {exc}") from exc
        return "\n".join(lines[-TAIL_LINES:])

    def kill(self, handle: BackendHandle) -> None:
        proc = self._proc(handle)
        pid = proc.pid if proc is not None else handle.pid
        if pid is None:
            return
        if proc is None:
            self._kill_group(pid, handle.task_id)
            self._procs.pop(pid, None)
            logger.info("crew: headless killed %s", handle.task_id)
            return
        stdin = getattr(proc, "stdin", None)
        if stdin is not None:
            with contextlib.suppress(OSError, ValueError):
                stdin.close()
        self._kill_group(pid, handle.task_id)
        try:
            proc.wait(timeout=KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            logger.warning(
                "crew: headless %s ignored SIGTERM, sending SIGKILL", handle.task_id
            )
            with contextlib.suppress(OSError):
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            try:
                proc.wait(timeout=KILL_GRACE_S)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise BackendError(
                    f"headless kill of {handle.task_id} did not reap the child: {exc}"
                ) from exc
        self._procs.pop(pid, None)
        logger.info("crew: headless killed %s", handle.task_id)

    @staticmethod
    def _kill_group(pid: int, task_id: str) -> None:
        """Best-effort SIGTERM to a process group; missing groups are fine."""
        try:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(os.getpgid(pid), signal.SIGTERM)
        except OSError as exc:
            raise BackendError(f"headless kill of {task_id} failed: {exc}") from exc


class TmuxBackend(Backend):
    """One tmux window per task in a ``clk-<project>`` session."""

    kind = "tmux"

    def __init__(self, session: str = "clk-crew", runner: Optional[Runner] = None) -> None:
        self.runner = runner or DEFAULT_RUNNER
        self.session = session

    def available(self) -> bool:
        try:
            result = self.runner.run(["tmux", "-V"], capture_output=True, text=True)
        except OSError:
            return False
        return result.returncode == 0

    def _target(self, task_id: str) -> str:
        return f"{self.session}:{task_id}"

    def spawn(
        self,
        task_id: str,
        cmd: List[str],
        cwd: Path | str,
        env: Optional[Dict[str, str]] = None,
    ) -> BackendHandle:
        shell_cmd = [f"{key}={value}" for key, value in (env or {}).items()]
        if shell_cmd:
            shell_cmd = ["env", *shell_cmd]
        window_cmd = [*shell_cmd, *cmd]
        try:
            session = self.runner.run(
                ["tmux", "has-session", "-t", self.session], capture_output=True, text=True
            )
            if session.returncode != 0:
                self.runner.run(
                    ["tmux", "new-session", "-d", "-s", self.session, "-c", str(cwd)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
            self.runner.run(
                ["tmux", "new-window", "-t", self.session, "-n", task_id, "-c", str(cwd), *window_cmd],
                capture_output=True,
                text=True,
                check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise BackendError(f"tmux spawn failed: {exc}") from exc
        logger.info("crew: tmux spawned %s in %s", task_id, self.session)
        return BackendHandle(kind=self.kind, task_id=task_id, target=self._target(task_id))

    def alive(self, handle: BackendHandle) -> bool:
        if handle.target is None:
            return False
        try:
            result = self.runner.run(
                ["tmux", "list-panes", "-t", handle.target], capture_output=True, text=True
            )
        except OSError:
            return False
        return result.returncode == 0

    def send_text(self, handle: BackendHandle, text: str) -> None:
        if handle.target is None:
            raise BackendError(f"tmux task {handle.task_id} has no window")
        try:
            self.runner.run(
                ["tmux", "send-keys", "-t", handle.target, "-l", "--", text],
                capture_output=True,
                text=True,
                check=True,
            )
            self.runner.run(
                ["tmux", "send-keys", "-t", handle.target, "Enter"],
                capture_output=True,
                text=True,
                check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise BackendError(f"tmux send to {handle.task_id} failed: {exc}") from exc

    def capture_tail(self, handle: BackendHandle) -> str:
        if handle.target is None:
            return ""
        try:
            result = self.runner.run(
                ["tmux", "capture-pane", "-p", "-S", f"-{TAIL_LINES}", "-t", handle.target],
                capture_output=True,
                text=True,
            )
        except OSError as exc:
            raise BackendError(f"tmux capture of {handle.task_id} failed: {exc}") from exc
        return result.stdout if result.returncode == 0 else ""

    def kill(self, handle: BackendHandle) -> None:
        if handle.target is None:
            return
        try:
            self.runner.run(
                ["tmux", "kill-window", "-t", handle.target], capture_output=True, text=True
            )
        except OSError as exc:
            raise BackendError(f"tmux kill of {handle.task_id} failed: {exc}") from exc
        logger.info("crew: tmux killed %s", handle.task_id)


class HerdrBackend(Backend):
    """A thin adapter over a ``herdr`` CLI binary.

    Fixed subcommand surface: ``--version`` for availability, ``run`` to
    spawn, ``send`` to type, ``log`` to read back, ``status`` for liveness,
    ``kill`` to stop. Point ``binary`` at a compatible CLI.
    """

    kind = "herdr"

    def __init__(self, binary: str = "herdr", runner: Optional[Runner] = None) -> None:
        self.runner = runner or DEFAULT_RUNNER
        self.binary = binary

    def available(self) -> bool:
        try:
            result = self.runner.run([self.binary, "--version"], capture_output=True, text=True)
        except OSError:
            return False
        return result.returncode == 0

    def spawn(
        self,
        task_id: str,
        cmd: List[str],
        cwd: Path | str,
        env: Optional[Dict[str, str]] = None,
    ) -> BackendHandle:
        del cwd, env
        try:
            self.runner.run(
                [self.binary, "run", task_id, "--", *cmd],
                capture_output=True,
                text=True,
                check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise BackendError(f"herdr spawn failed: {exc}") from exc
        logger.info("crew: herdr spawned %s", task_id)
        return BackendHandle(kind=self.kind, task_id=task_id, target=task_id)

    def alive(self, handle: BackendHandle) -> bool:
        try:
            result = self.runner.run(
                [self.binary, "status", handle.task_id], capture_output=True, text=True
            )
        except OSError:
            return False
        return result.returncode == 0

    def send_text(self, handle: BackendHandle, text: str) -> None:
        try:
            self.runner.run(
                [self.binary, "send", handle.task_id, text],
                capture_output=True,
                text=True,
                check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise BackendError(f"herdr send to {handle.task_id} failed: {exc}") from exc

    def capture_tail(self, handle: BackendHandle) -> str:
        try:
            result = self.runner.run(
                [self.binary, "log", handle.task_id], capture_output=True, text=True
            )
        except OSError as exc:
            raise BackendError(f"herdr log of {handle.task_id} failed: {exc}") from exc
        return result.stdout if result.returncode == 0 else ""

    def kill(self, handle: BackendHandle) -> None:
        try:
            self.runner.run(
                [self.binary, "kill", handle.task_id], capture_output=True, text=True
            )
        except OSError as exc:
            raise BackendError(f"herdr kill of {handle.task_id} failed: {exc}") from exc
        logger.info("crew: herdr killed %s", handle.task_id)


def select_backend(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    runner: Optional[Runner] = None,
    log_dir: Optional[Path | str] = None,
) -> Backend:
    """Pick a backend: tmux when on PATH and configured or auto, else headless.

    ``cfg`` keys: ``backend`` (``auto``/``tmux``/``headless``/``herdr``),
    ``project`` (the ``clk-<project>`` tmux session name part). A named
    backend that is not available falls back to headless with a warning.
    """
    cfg = cfg or {}
    name = str(cfg.get("backend", "auto")).lower()
    project = str(cfg.get("project") or "crew")
    tmux = TmuxBackend(session=f"clk-{project}", runner=runner)
    herdr = HerdrBackend(runner=runner)
    if name == "headless":
        return HeadlessBackend(log_dir=log_dir, runner=runner)
    if name == "herdr":
        if herdr.available():
            return herdr
        logger.warning("crew: herdr backend not available, falling back to headless")
        return HeadlessBackend(log_dir=log_dir, runner=runner)
    if name == "tmux":
        if tmux.available():
            return tmux
        logger.warning("crew: tmux backend not available, falling back to headless")
        return HeadlessBackend(log_dir=log_dir, runner=runner)
    if name != "auto":
        logger.warning("crew: unknown backend %r, using auto", name)
    if tmux.available():
        return tmux
    return HeadlessBackend(log_dir=log_dir, runner=runner)
