"""The one place a worker command is judged before it starts.

Every backend (headless subprocess, tmux window, herdr pane) calls
:func:`authorize_launch` first, so a worker command cannot bypass the safety
hook by choosing a different multiplexer. The prompt argument a provider reads
is data and is not part of the judged line.
"""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path
from typing import List, Optional, Sequence

from ..log import get_logger

logger = get_logger(__name__)

#: Argument names that carry a prompt rather than a command.
PROMPT_ARG_NAMES = frozenset({
    "--prompt", "-p", "--message", "-m", "--input", "--query", "-q",
})


def launch_display(cmd: Sequence[str]) -> str:
    """The command line without the data a provider reads as its prompt."""
    kept: List[str] = []
    index = 0
    while index < len(cmd):
        token = cmd[index]
        if token == "--":
            break
        if token in PROMPT_ARG_NAMES and index + 1 < len(cmd):
            index += 2
            continue
        kept.append(token)
        index += 1
    return shlex.join(kept or list(cmd[:1]))


def _ask_operator(question: str) -> bool:
    """Ask once at a terminal. Anything but an explicit yes is a no."""
    try:
        answer = input(question).strip().lower()
    except (EOFError, OSError):
        return False
    return answer in {"y", "yes"}


def stdin_isatty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def authorize_launch(
    cmd: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    environ: Optional[dict] = None,
) -> Optional[str]:
    """Return a refusal reason, or None when the command may start.

    With the hook off this returns None immediately. A denied command always
    refuses; an ask refuses unless a terminal operator approves it.
    """
    env = dict(os.environ if environ is None else environ)
    try:
        from ..config import project_paths
        from ..container import safety_hook_enabled
        from ..policy import Policy

        if not safety_hook_enabled(environ=env):
            return None
        paths = project_paths(Path(cwd) if cwd else Path.cwd())
        # argv, not a shell string: no shell reads this line.
        verdict = Policy(paths).check(action="argv", target=launch_display(cmd))
    except Exception as exc:  # noqa: BLE001 - a broken policy stops the launch
        logger.warning("launch: policy check failed: %s", exc)
        return f"could not judge the command: {exc}"
    if verdict.denied:
        return verdict.reason
    if verdict.ask:
        if stdin_isatty() and _ask_operator(f"{verdict.reason}. Run anyway? [y/N] "):
            return None
        if stdin_isatty():
            return f"{verdict.reason} (declined)"
        return f"{verdict.reason} (not confirmed)"
    return None
