"""Direct-PR ship mode: open, poll and merge a pull request.

``direct-pr`` replaces the local merge with a push and a PR. Every git/gh
command goes through one injectable runner, so the tests use a fake and the
watcher can poll without a model. A missing ``gh`` or a repo with no remote
degrades to local-only with a status line, so a slice still lands on the
machine.

Idea from firstmate/gnhf (MIT, Kun Chen).
"""

from __future__ import annotations

import fcntl
import json
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional, Sequence

from ...config import Paths, save_json
from ...log import get_logger
from .modes import ShipPolicy
from .state import META_FILE, append_status, task_dir

logger = get_logger(__name__)

#: Files a crewmate writes to override the generated PR title and body.
PR_TITLE_FILE = "PR_TITLE.md"
PR_BODY_FILE = "PR_BODY.md"

#: A remote with no URL (no ``origin``) means there is nowhere to push.
NO_REMOTE = "no remote"

#: The markers written as a PR moves through open, poll, merge or give up.
MARK_PR_OPENED = "PR_OPENED"
MARK_PR_DEGRADED = "PR_DEGRADED"
MARK_PR_LOST = "PR_LOST"
MARK_PR_SKIPPED = "PR_SKIPPED"
MARK_PR_MERGED = "PR_MERGED"
#: A PR whose checks are not green yet; recorded once while the watcher waits.
MARK_PR_WAITING = "PR_WAITING"
#: A crewmate's title/body file that exists but could not be read, so the generated text was used.
MARK_PR_TEXT_FALLBACK = "PR_TEXT_FALLBACK"

#: A command runner: argv plus an optional working directory.
Runner = Callable[..., "CommandResult"]


@dataclass
class CommandResult:
    """One command's outcome: return code, stdout and stderr."""

    returncode: int
    stdout: str
    stderr: str


@dataclass
class PrStatus:
    """A PR's state as ``gh pr view`` reports it."""

    state: str = ""
    merge_state: str = ""
    merged: bool = False
    available: bool = False
    # The PR this status was read from, so a later merge cannot act on another PR.
    target: str = ""


@dataclass
class PrResult:
    """The outcome of one PR operation (open, poll or merge)."""

    ok: bool
    degraded: bool
    url: str = ""
    reason: str = ""


def run_command(argv: Sequence[str], cwd: Optional[Path] = None) -> CommandResult:
    """Run one command outside the model, capturing its output."""
    try:
        proc = subprocess.run(
            [str(part) for part in argv],
            cwd=None if cwd is None else str(cwd),
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        return CommandResult(127, "", str(exc))
    return CommandResult(proc.returncode, proc.stdout, proc.stderr)


def _pr_text(paths: Paths, task: Any, policy: ShipPolicy) -> tuple[str, str]:
    """The PR title and body: the crewmate's files when ``pr_manual``, else the task."""
    default_title = f"[crew] {task.id}: {task.title}"
    default_body = f"Crew slice `{task.id}` on `{task.branch}`."
    if not policy.pr_manual:
        return default_title, default_body
    directory = task_dir(paths, task.id)

    def note(path: Path, exc: OSError) -> None:
        append_status(paths, task.id, MARK_PR_TEXT_FALLBACK, f"{path.name}: {exc}")

    title = _read_override(directory / PR_TITLE_FILE, default_title, note=note)
    body = _read_override(directory / PR_BODY_FILE, default_body, note=note)
    return title, body


def _read_override(
    path: Path,
    default: str,
    *,
    note: Optional[Callable[[Path, OSError], None]] = None,
) -> str:
    """A crewmate's override file, stripped; the default when it is absent or blank.

    A file that exists but cannot be read is reported through ``note`` (a status
    line) as well as the log, so the fallback to the generated text is visible.
    """
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return default
    except OSError as exc:
        logger.warning("crew: cannot read %s: %s", path, exc)
        if note is not None:
            note(path, exc)
        return default
    return text or default


@contextmanager
def _pr_lock(paths: Paths, task: Any) -> Iterator[None]:
    """Serialize PR updates across processes, even when save_json replaces meta.json."""
    directory = task_dir(paths, task.id)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".pr.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _record_pr(
    paths: Paths,
    task: Any,
    url: str,
    *,
    state: str = "open",
    pr_yolo: Optional[bool] = None,
) -> bool:
    """Store the PR url/state on the task's ``meta.json`` so a later tick can find it.

    ``pr_yolo`` records the merge policy that was in force when the PR opened, so
    a later tick does not have to re-read the project config.
    """
    with _pr_lock(paths, task):
        path = task_dir(paths, task.id) / META_FILE
        try:
            raw: Dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        if state == "merged" and raw.get("pr_url") not in (None, "", url):
            return False
        raw["pr_url"] = url
        raw["pr_state"] = state
        if pr_yolo is not None:
            raw["pr_yolo"] = bool(pr_yolo)
        save_json(path, raw)
    logger.info("crew: recorded PR url for %s: %s", task.id, url)
    return True


def open_pr(
    paths: Paths,
    task: Any,
    policy: ShipPolicy,
    runner: Runner = run_command,
) -> PrResult:
    """Push the task branch and open a PR; degrade to local-only when gh or a remote is missing.

    The push and the ``gh pr create`` both run in the slice worktree. A missing
    ``gh`` or a repo with no ``origin`` returns ``degraded`` so the caller can
    fall back to the local merge.
    """
    worktree = Path(task.worktree)
    branch = task.branch or f"{policy.branch_prefix}{task.id}"

    try:
        probe = runner(["gh", "--version"], cwd=worktree)
    except (FileNotFoundError, OSError) as exc:
        return PrResult(ok=False, degraded=True, reason=f"gh not available: {exc}")
    if probe.returncode != 0:
        return PrResult(
            ok=False, degraded=True,
            reason=f"gh not available: {probe.stderr.strip() or probe.stdout.strip()}",
        )

    try:
        remote = runner(["git", "remote", "get-url", "origin"], cwd=worktree)
    except (FileNotFoundError, OSError) as exc:
        return PrResult(ok=False, degraded=True, reason=f"{NO_REMOTE}: {exc}")
    if remote.returncode != 0:
        return PrResult(
            ok=False, degraded=True,
            reason=f"{NO_REMOTE}: {remote.stderr.strip() or remote.stdout.strip()}",
        )

    try:
        pushed = runner(["git", "push", "-u", "origin", f"HEAD:{branch}"], cwd=worktree)
    except (FileNotFoundError, OSError) as exc:
        return PrResult(ok=False, degraded=True, reason=f"push failed: {exc}")
    if pushed.returncode != 0:
        return PrResult(
            ok=False, degraded=True,
            reason=f"push failed: {pushed.stderr.strip() or pushed.stdout.strip()}",
        )

    title, body = _pr_text(paths, task, policy)
    try:
        created = runner(
            ["gh", "pr", "create", "--head", branch, "--title", title, "--body", body],
            cwd=worktree,
        )
    except (FileNotFoundError, OSError) as exc:
        return PrResult(ok=False, degraded=True, reason=f"gh pr create failed: {exc}")
    if created.returncode != 0:
        # The branch is already on the remote, so a PR that could not be opened
        # leaves the slice unresolved. Degrade to the local merge rather than
        # orphaning the work.
        return PrResult(
            ok=False, degraded=True,
            reason=f"gh pr create failed: {created.stderr.strip() or created.stdout.strip()}",
        )
    url = created.stdout.strip().splitlines()[-1].strip() if created.stdout.strip() else ""
    if not url:
        return PrResult(
            ok=False, degraded=True,
            reason="gh pr create returned no PR url; nothing recorded",
        )
    _record_pr(paths, task, url, state="open", pr_yolo=policy.yolo)
    return PrResult(ok=True, degraded=False, url=url, reason="opened")


def _recorded_pr_url(paths: Paths, task: Any) -> str:
    path = task_dir(paths, task.id) / META_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(raw, dict):
        return ""
    return str(raw.get("pr_url") or "")


def poll_pr(
    paths: Paths,
    task: Any,
    runner: Runner = run_command,
    *,
    target: Optional[str] = None,
) -> PrStatus:
    """Read a PR's state and merge status; ``available`` is False when there is no target.

    The recorded PR url is the default target; an explicit ``target`` overrides it.
    Without either, ``gh pr view`` would fall back to the current branch, which can
    inspect a different PR, so the call is refused. The call runs from the repo
    root, not the slice worktree, so a worktree removed after the PR opened
    cannot turn the poll into a missing-directory failure.
    """
    url = target or _recorded_pr_url(paths, task)
    if not url:
        return PrStatus(available=False)
    argv = ["gh", "pr", "view", url, "--json", "state,mergeStateStatus"]
    try:
        result = runner(argv, cwd=paths.root)
    except (FileNotFoundError, OSError):
        return PrStatus(available=False)
    if result.returncode != 0:
        return PrStatus(available=False)
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return PrStatus(available=False)
    if not isinstance(payload, dict):
        return PrStatus(available=False)
    state = str(payload.get("state") or "")
    if state not in {"OPEN", "CLOSED", "MERGED"}:
        return PrStatus(available=False)
    merge_state = str(payload.get("mergeStateStatus") or "")
    return PrStatus(
        state=state,
        merge_state=merge_state,
        merged=(state == "MERGED"),
        available=True,
        target=url,
    )


def merge_pr(
    paths: Paths,
    task: Any,
    status: PrStatus,
    runner: Runner = run_command,
    *,
    target: Optional[str] = None,
) -> PrResult:
    """Merge a PR with ``gh pr merge`` only when it is open and clean.

    An already-merged PR is a no-op success. Anything else is reported as not
    green and left alone, so the caller can wait for the checks. The recorded
    PR url is the default target; an explicit ``target`` overrides it. Without
    either, ``gh pr merge`` would fall back to the current branch, which can
    act on a different PR, so the call is refused. The status must have been read
    from that same target: a clean result for one PR must never authorize merging
    another.
    """
    # A caller that passed no explicit target and whose status carries no target of its
    # own (a legacy/manual call) is still judged on greenness before the url question.
    if status.state == "MERGED" or status.merged:
        url = target or _recorded_pr_url(paths, task)
        if not url:
            # Nothing is left to do and nothing was recorded; that is success.
            return PrResult(ok=True, degraded=False, reason="already merged")
        # A status with no target of its own (or no inspection at all) cannot prove
        # it describes the recorded PR, so it must not authorize recording it merged.
        if not status.available or not status.target:
            return PrResult(
                ok=False, degraded=False,
                reason="PR status carries no target; refusing to record it as merged",
            )
        if status.target != url:
            return PrResult(
                ok=False, degraded=False,
                reason=f"PR status was read from {status.target}, not {url}; refusing to merge",
            )
        if not _record_pr(paths, task, url, state="merged"):
            return PrResult(ok=False, degraded=False, reason="tracked PR changed")
        return PrResult(ok=True, degraded=False, reason="already merged")
    if status.state != "OPEN" or status.merge_state != "CLEAN":
        return PrResult(
            ok=False, degraded=False,
            reason=f"PR not green: state={status.state} merge_state={status.merge_state}",
        )
    url = target or _recorded_pr_url(paths, task)
    if not url:
        return PrResult(ok=False, degraded=False, reason="no recorded PR url to merge")
    # The status must be an actual inspection of this PR. A status that was never
    # read, or that names no target, must not authorize a merge.
    if not status.available or not status.target:
        return PrResult(
            ok=False, degraded=False,
            reason="PR status carries no target; refusing to merge",
        )
    if status.target != url:
        return PrResult(
            ok=False, degraded=False,
            reason=(
                "PR status was read from "
                f"{status.target}, not {url}; refusing to merge"
            ),
        )
    # Run from the repo root, not the slice worktree, so a worktree removed after
    # the PR opened cannot turn the merge into a missing-directory failure.
    argv = ["gh", "pr", "merge", url, "--merge"]
    try:
        merged = runner(argv, cwd=paths.root)
    except (FileNotFoundError, OSError) as exc:
        return PrResult(ok=False, degraded=True, reason=f"gh pr merge failed: {exc}")
    if merged.returncode != 0:
        return PrResult(
            ok=False, degraded=False,
            reason=f"gh pr merge failed: {merged.stderr.strip() or merged.stdout.strip()}",
        )
    if not _record_pr(paths, task, url, state="merged"):
        return PrResult(ok=False, degraded=False, reason="tracked PR changed")
    return PrResult(ok=True, degraded=False, reason="merged")
