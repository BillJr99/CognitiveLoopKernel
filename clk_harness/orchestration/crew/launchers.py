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
from .modes import MODE_DIRECT_PR, ShipPolicy
from .state import CrewTask, task_dir
from .worktrees import wt_dir

logger = get_logger(__name__)

#: The standing ship rule every brief carries. It names the local marker
#: protocol, never a private tool.
SHIP_POLICY = (
    "Ship policy: finish the task objective, keep the worktree clean, commit "
    "the result on the task branch, and report the commit sha with test "
    "evidence. Do not merge."
)


def _policy_text(policy: Union[str, ShipPolicy, None], task: Optional[CrewTask] = None) -> str:
    """A caller-supplied policy as text; structured policies describe their mode and branch.

    The branch is the task's own (``<branch_prefix><task id>``), and a ``direct-pr`` policy
    names the actions that mode carries: push the branch, open a PR, write the PR itself when
    ``pr_manual``, and merge without asking only when ``yolo``.
    """
    if policy is None:
        return SHIP_POLICY
    if isinstance(policy, str):
        return policy
    mode = getattr(policy, "mode", "") or "custom"
    prefix = getattr(policy, "branch_prefix", "") or ""
    if task is not None and prefix:
        branch = f"{prefix}{task.id}"
    elif prefix:
        branch = prefix
    else:
        branch = "the task branch"
    if mode == MODE_DIRECT_PR:
        steps = [f"push {branch} and open a PR"]
        if getattr(policy, "pr_manual", False):
            steps.append("write the PR title and body yourself")
        steps.append("keep the worktree clean")
        steps.append("report the commit sha with test evidence")
        steps.append("merge without asking" if getattr(policy, "yolo", False) else "do not merge")
        return f"Ship policy ({mode}): " + "; ".join(steps) + "."
    return (
        f"Ship policy ({mode}): commit on {branch}, keep the worktree clean, "
        "and report the commit sha with test evidence. Do not merge."
    )

#: A profile name to model, or a callable resolving one.
ProfileMap = Union[Mapping[str, str], Callable[[str], Optional[str]]]


def _resolve_model(
    profile: str,
    profiles: Optional[ProfileMap],
    env: Mapping[str, str],
    default: Optional[str] = None,
) -> Optional[str]:
    """The model for ``profile``: profile map, then CLK_PI_MODEL, then a default."""
    model = ""
    if profiles is None:
        model = ""
    elif callable(profiles):
        model = profiles(profile) or ""
    else:
        model = profiles.get(profile, "") or ""
    model = model.strip() or env.get("CLK_PI_MODEL", "").strip()
    return model or (default.strip() if default else None)


def command_for(
    task: CrewTask,
    *,
    command: Optional[str] = None,
    profiles: Optional[ProfileMap] = None,
    env: Optional[Mapping[str, str]] = None,
    workdir: Optional[Path] = None,
    default_model: Optional[str] = None,
) -> List[str]:
    """The pi command for ``task``, with the model from its profile.

    When no command is configured and pi is not on PATH, the local
    ``.clk/tools/pi/bin/pi`` under the resolved worktree is used only if it
    exists and is executable; otherwise this raises instead of returning a
    command that cannot start.
    """
    environment = dict(os.environ if env is None else env)
    executable = command or "pi"
    if command:
        resolved = executable
    else:
        found = shutil.which(executable)
        if found is not None:
            resolved = found
        else:
            root = Path(workdir) if workdir is not None else Path(task.worktree or ".")
            local = root / ".clk" / "tools" / "pi" / "bin" / "pi"
            if not (local.exists() and os.access(local, os.X_OK)):
                raise ValueError(f"pi CLI not found locally or on PATH; looked at {local}")
            resolved = str(local)
    model = _resolve_model(task.profile or "", profiles, environment, default_model)
    return [resolved, "--model", model] if model else [resolved]


def build_brief(task: CrewTask, policy: Union[str, ShipPolicy, None] = SHIP_POLICY) -> str:
    """The brief text: objective, the s02 marker protocol, and the ship policy."""
    return (
        f"# {task.title}\n\n"
        f"## Task objective\n{task.title}\n\n"
        f"## Marker protocol\n{instructions_text(task)}\n\n"
        f"## Ship policy\n{_policy_text(policy, task)}\n"
    )


def write_brief(path: Path, task: CrewTask, policy: Union[str, ShipPolicy, None] = SHIP_POLICY) -> Path:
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
        default_model: Optional[str] = None,
        clock: Optional[Callable[[], str]] = None,
    ) -> None:
        self.backend = backend or HeadlessBackend()
        self.command = command
        self.profiles = profiles
        self.default_model = default_model
        # Reserved for briefs that need a timestamp; kept out of the command path.
        self.clock = clock

    def command_for(
        self, task: CrewTask, *,
        workdir: Optional[Path] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> List[str]:
        return command_for(
            task, command=self.command, profiles=self.profiles,
            workdir=workdir, env=env, default_model=self.default_model,
        )

    def launch(
        self,
        task: CrewTask,
        *,
        backend: Optional[Backend] = None,
        paths: Optional[Paths] = None,
        brief_path: Optional[Path] = None,
        policy: Union[str, ShipPolicy, None] = None,
    ) -> BackendHandle:
        active = backend or self.backend
        if paths is None:
            raise ValueError("PiLauncher.launch needs Paths to resolve the worktree")
        cwd = Path(task.worktree) if task.worktree else wt_dir(paths, task.id)
        cwd.mkdir(parents=True, exist_ok=True)
        target = brief_path or (task_dir(paths, task.id) / "brief.md")
        write_brief(target, task, policy)

        environment: Dict[str, str] = {}
        environment["CLK_TASK_ID"] = task.id
        environment["CLK_CREW_DIR"] = str(task_dir(paths, task.id))
        environment["CLK_BRIEF_PATH"] = str(target)

        cmd = self.command_for(task, workdir=cwd)
        logger.info("crew: launching %s in %s", self.kind, cwd)
        return active.spawn(task.id, cmd, cwd, environment)
