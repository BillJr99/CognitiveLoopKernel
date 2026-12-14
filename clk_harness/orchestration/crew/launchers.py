"""Crewmate launchers: command line, brief file and launch for one task.

A launcher owns one agent kind. ``PiLauncher`` builds the pi harness command
(``--model <profile model>``), writes the task brief next to the marker files,
and starts the process through an injected :class:`Backend` in the task's
worktree. The ``Launcher`` protocol lets codex, claude and gemini join later;
only pi ships now.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Protocol, Union

from ...config import Paths
from ...log import get_logger
from .backends import Backend, BackendHandle, HeadlessBackend
from .markers import instructions_text
from .state import CrewTask, task_dir
from .worktrees import wt_dir

logger = get_logger(__name__)

#: Free route used when a profile does not name a model.
DEFAULT_PI_MODEL = "llmproxy/flagship__free"

#: The standing ship rule every brief carries.
SHIP_POLICY = (
    "Ship policy: commit on the task branch, keep the tree clean, run "
    "bill-precheck, push the branch and report CODED with the sha. Do not merge."
)

#: A profile name to model, or a callable resolving one.
ProfileMap = Union[Mapping[str, str], Callable[[str], Optional[str]]]


def _resolve_model(
    profile: str,
    profiles: Optional[ProfileMap],
    env: Mapping[str, str],
) -> str:
    """The model for ``profile``: profile map first, then CLK_PI_MODEL, then free."""
    model = ""
    if profiles is None:
        model = ""
    elif callable(profiles):
        model = profiles(profile) or ""
    else:
        model = profiles.get(profile, "") or ""
    return model.strip() or env.get("CLK_PI_MODEL", "").strip() or DEFAULT_PI_MODEL


def command_for(
    task: CrewTask,
    *,
    command: Optional[str] = None,
    profiles: Optional[ProfileMap] = None,
    env: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """The pi command for ``task``, with the model from its profile."""
    environment = dict(os.environ if env is None else env)
    executable = command or "pi"
    if command:
        resolved = executable
    else:
        resolved = shutil.which(executable) or str(
            Path(task.worktree or ".") / ".clk" / "tools" / "pi" / "bin" / "pi"
        )
    model = _resolve_model(task.profile or "", profiles, environment)
    return [resolved, "--model", model]


def build_brief(task: CrewTask, policy: str = SHIP_POLICY) -> str:
    """The brief text: objective, the s02 marker protocol, and the ship policy."""
    return (
        f"# {task.title}\n\n"
        f"## Task objective\n{task.title}\n\n"
        f"## Marker protocol\n{instructions_text(task)}\n\n"
        f"## Ship policy\n{policy}\n"
    )


def write_brief(path: Path, task: CrewTask, policy: str = SHIP_POLICY) -> Path:
    """Write the brief atomically so a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(build_brief(task, policy), encoding="utf-8")
    os.replace(tmp, path)
    logger.info("crew: wrote brief %s", path)
    return path


class Launcher(Protocol):
    """One agent kind's launcher: command, brief and spawn."""

    kind: str

    def command_for(self, task: CrewTask) -> List[str]: ...

    def launch(
        self,
        task: CrewTask,
        *,
        backend: Backend,
        paths: Optional[Paths] = None,
        brief_path: Optional[Path] = None,
    ) -> BackendHandle: ...


class PiLauncher:
    """Launch a pi session in the task worktree through a backend."""

    kind = "pi"

    def __init__(
        self,
        backend: Optional[Backend] = None,
        *,
        command: Optional[str] = None,
        profiles: Optional[ProfileMap] = None,
        clock: Optional[Callable[[], str]] = None,
    ) -> None:
        self.backend = backend or HeadlessBackend()
        self.command = command
        self.profiles = profiles
        # Reserved for briefs that need a timestamp; kept out of the command path.
        self.clock = clock

    def command_for(self, task: CrewTask) -> List[str]:
        return command_for(task, command=self.command, profiles=self.profiles)

    def launch(
        self,
        task: CrewTask,
        *,
        backend: Optional[Backend] = None,
        paths: Optional[Paths] = None,
        brief_path: Optional[Path] = None,
    ) -> BackendHandle:
        active = backend or self.backend
        if paths is None:
            raise ValueError("PiLauncher.launch needs Paths to resolve the worktree")
        cwd = Path(task.worktree) if task.worktree else wt_dir(paths, task.id)
        cwd.mkdir(parents=True, exist_ok=True)
        target = brief_path or (task_dir(paths, task.id) / "brief.md" if paths else cwd / "brief.md")
        write_brief(target, task)

        environment: Dict[str, str] = dict(os.environ)
        crew = task_dir(paths, task.id) if paths else cwd
        environment["CLK_TASK_ID"] = task.id
        environment["CLK_CREW_DIR"] = str(crew)
        environment["CLK_BRIEF_PATH"] = str(target)

        cmd = self.command_for(task)
        logger.info("crew: launching %s in %s", self.kind, cwd)
        return active.spawn(task.id, cmd, cwd, environment)
