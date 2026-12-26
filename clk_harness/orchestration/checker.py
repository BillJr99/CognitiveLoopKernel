"""Slice 4: a separate checker writes a test for a kept result.

A separate agent sees the requirement and where the result is, never the
producer's text, reasoning or score, and writes one script. The script runs
through :mod:`clk_harness.orchestration.sandbox` in the experiment worktree,
with a timeout and the project policy applied. The last non-empty output line
must be exactly PASS or FAIL, and PASS needs exit code 0; anything else is
insufficient: no receipt, never a pass and never a fail.

Idea from omega (https://github.com/future-agi/omega, Apache-2.0): a separate
checker grades the result instead of the producer grading its own work. No
omega code was copied.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from ..config import Paths
from ..log import get_logger, log_exception
from . import sandbox as _sandbox

logger = get_logger(__name__)

_FENCE_RE = re.compile(r"```(?:python|py|bash|sh)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)


@dataclass
class CheckerResult:
    """The outcome of one checker run.

    ``verdict`` is ``"pass"``, ``"fail"`` or None (insufficient). A script path
    is kept even when the verdict is insufficient, so the run record can name
    what ran.
    """

    verdict: Optional[str] = None
    script_path: Optional[str] = None
    reason: str = ""


def build_prompt(requirement: str, worktree: str) -> str:
    """The checker prompt: the requirement and where the result is, nothing else."""
    return (
        "Write one Python script that checks the requirement against the result.\n\n"
        f"Requirement: {requirement}\n"
        f"Result: {worktree}\n\n"
        "Reply with the script in a single ```python fenced block. The script must "
        "print exactly PASS or FAIL as its last non-empty line, and exit 0 for PASS."
    )


def extract_script(text: str) -> Optional[str]:
    """The script from a checker reply: a fenced block, or None."""
    if not text:
        return None
    match = _FENCE_RE.search(text)
    if match:
        return match.group(1).strip() or None
    return None


def save_script(paths: Paths, subject: str, script: str) -> Optional[Path]:
    """Save the checker script under ``.clk/runs/checker/``."""
    directory = Path(paths.runs) / "checker"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{subject}.py"
        path.write_text(script + "\n", encoding="utf-8")
        return path
    except Exception as exc:
        log_exception("orchestration.checker.save_script", exc)
        return None


def parse_output(output: str, returncode: Optional[int]) -> Optional[str]:
    """pass, fail, or None (insufficient).

    The last non-empty line must be exactly PASS or FAIL. PASS needs exit 0;
    a crash, a timeout, no line, or PASS with a non-zero exit is insufficient.
    """
    if returncode is None:
        return None
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    if not lines:
        return None
    last = lines[-1]
    if last == "PASS":
        return "pass" if returncode == 0 else None
    if last == "FAIL":
        return "fail"
    return None


def run_checker(
    paths: Paths,
    worktree: Optional[Path],
    requirement: str,
    subject: str,
    *,
    runner: Any,
    timeout: int = 120,
    in_container_fn: Any = None,
    docker_available_fn: Any = None,
    container_runner: Any = None,
    image: str = "clk",
) -> CheckerResult:
    """Dispatch the checker, save its script, run it sandboxed, read the verdict."""
    if worktree is None:
        return CheckerResult(None, reason="no experiment worktree")
    prompt = build_prompt(requirement, str(worktree))
    try:
        run = runner.run(
            "checker", prompt, extra={"loop": "checker", "checker": True}, dry_run=False,
        )
    except Exception as exc:
        log_exception("orchestration.checker.dispatch", exc)
        return CheckerResult(None, reason=f"checker dispatch failed: {exc}")
    text = getattr(getattr(run, "response", None), "text", "") or ""
    script = extract_script(text)
    if not script:
        return CheckerResult(None, reason="no script in the checker reply")
    script_path = save_script(paths, subject, script)
    if script_path is None:
        return CheckerResult(None, reason="could not save the script")
    from ..policy import Policy

    policy = Policy(paths=Paths(root=worktree))
    result = _sandbox.run_sandboxed(
        script_path, worktree, timeout=timeout, policy=policy,
        in_container_fn=in_container_fn, docker_available_fn=docker_available_fn,
        container_runner=container_runner, image=image,
    )
    if result.insufficient:
        return CheckerResult(None, script_path=str(script_path), reason=result.reason)
    verdict = parse_output(result.output, result.returncode)
    if verdict is None:
        return CheckerResult(None, script_path=str(script_path), reason="no verdict")
    return CheckerResult(verdict, script_path=str(script_path))
