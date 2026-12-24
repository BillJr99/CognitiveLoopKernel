"""Fail-closed permission policy for worker commands.

Three outcomes, in order:

* ``denied``: a secret path or a key value. Refused outright.
* ``ask``: a destructive action (force push, history rewrite, sudo, a network
  delete). The operator decides.
* ``recycled``: a plain delete. The target moves to ``.clk/recycle/`` and a
  provenance line records what moved where.

Everything else passes. A secret value is never copied into a message, so the
verdict names the field and not its content.
"""

from __future__ import annotations

import re
import shlex
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from .config import Paths
from .log import get_logger

logger = get_logger(__name__)

RECYCLE_DIR = "recycle"
PROVENANCE_NAME = "PROVENANCE.log"

#: Substrings that mark a target as holding credentials.
SECRET_PATH_PARTS = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".netrc",
    ".git-credentials",
    ".config/gh",
    "keystore",
)

#: Destructive command shapes. Each entry matches anywhere in the command text.
#: Words that make a shell command destructive.
FORCE_FLAGS = {"--force", "-f", "--delete", "-D", "--delete-branch"}
REWRITE_SUBCOMMANDS = {("git", "reset"), ("git", "checkout"), ("git", "clean")}
RM_RECURSIVE = {"-r", "-R", "--recursive"}

_SPLIT_RE = re.compile(r"[;|&]+|&&|\|\|")


def _command_segments(target: str) -> List[List[str]]:
    """Split a shell line into simple commands, on ; | & and && ||."""
    out: List[List[str]] = []
    for chunk in _SPLIT_RE.split(target):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            out.append(shlex.split(chunk, comments=False, posix=True))
        except ValueError:
            # An unbalanced quote is still worth judging; fall back to words.
            out.append(chunk.split())
    return [seg for seg in out if seg]


def is_destructive(target: str) -> str:
    """Why ``target`` is destructive, or "" when it is not.

    Flags are compared as flags rather than matched by a regex, so
    ``rm -fr``, ``rm -r -f`` and ``rm --recursive --force`` all count, and
    ``grep -rf pattern file`` does not.
    """
    for seg in _command_segments(target):
        head = seg[0].lower() if seg else ""
        args = seg[1:]
        lowered = {a.lower() for a in args}
        flags = {a.lower() for a in args if a.startswith("-")}

        if head == "sudo":
            return "uses sudo"
        if head == "rm":
            rm_joined = "".join(a.lstrip("-").lower() for a in args if a.startswith("-"))
            recursive = bool(lowered & RM_RECURSIVE) or "r" in rm_joined or "R" in rm_joined
            forceful = bool(flags & FORCE_FLAGS) or "f" in rm_joined
            if recursive and forceful:
                return "removes recursively and forcefully"
            if lowered & {"--no-preserve-root"}:
                return "can remove the root filesystem"
        if head == "shutil.rmtree" or "shutil.rmtree" in target:
            return "deletes a whole tree in code"
        joined = "".join(a.lstrip("-").lower() for a in args if a.startswith("-"))
        if head == "git" and args:
            sub = args[0].lower()
            if sub == "push":
                # Combined short flags such as -fdf carry force too.
                if "force" in joined or any(a.startswith("+") for a in args):
                    return "force pushes"
                if "forcewithlease" in joined:
                    return "force pushes with a lease"
                if "delete" in joined or any(a.startswith(":") for a in args):
                    return "deletes a remote ref"
            elif sub == "reset" and "hard" in joined:
                return "rewrites history"
            elif sub == "clean" and "f" in joined and ("x" in joined or "d" in joined):
                return "cleans untracked files forcefully"
            elif sub in {"branch", "tag"}:
                if "d" in joined or "delete" in joined:
                    return f"deletes a {sub}"
    return ""


# A credential written out: a name that ends in a secret word, then ``=``,
# then a value. Case-insensitive, so ``export api_key=x`` and ``password=y``
# count; plain names such as ``max_tokens`` and ``key`` do not.
_SECRET_SUFFIX = (
    "SECRET", "PASSWORD", "PASSWD", "PASS", "TOKEN", "APIKEY",
    "KEY", "ACCESS_KEY", "PRIVATE_KEY",
)
_KEY_VALUE_RE = re.compile(r"(?<![\w.])(--?)?([A-Za-z][A-Za-z0-9_]*)\s*=\s*\S+", re.IGNORECASE)


def _is_secret_name(name: str) -> bool:
    """Whether ``name`` reads as a credential name.

    Only a name that ends in a secret word counts, so ``api_key`` and
    ``password`` are caught while ``max_tokens`` and ``key`` are not.
    """
    upper = name.upper().rstrip("_")
    for word in _SECRET_SUFFIX:
        target = word.strip("_")
        # A bare ``key`` is not a credential name; ``api_key`` and ``_KEY``
        # suffixes are.
        if upper == target and target != "KEY":
            return True
        if upper.endswith("_" + target):
            return True
    return False


@dataclass
class Verdict:
    """One policy decision about one target."""

    allowed: bool = True
    denied: bool = False
    ask: bool = False
    recycled: bool = False
    moved_to: Optional[str] = None
    reason: str = ""
    field: Optional[str] = None


    def value_leaked(self, secret: str) -> bool:
        """True when this verdict's own text carries the secret value."""
        return bool(secret) and secret in self.reason

@dataclass
class Policy:
    """Policy checks against one project."""

    paths: Paths
    environ: Mapping[str, str] = field(default_factory=dict)
    recycle: Path = field(init=False)

    def __post_init__(self) -> None:
        self.recycle = self.paths.clk / RECYCLE_DIR

    # --- hooks -----------------------------------------------------------

    def hook_enabled(self, extra_args: Optional[List[str]] = None) -> bool:
        """Resolve the safety-hook default: explicit flag, then config, then native default."""
        args = list(extra_args or [])
        if "--no-hook" in args:
            return False
        if "--hook" in args:
            return True
        override = self.environ.get("_CLK_HOOK")
        if override is not None:
            return override.lower() == "true"
        try:
            from .config import load_clk_config

            team = load_clk_config(self.paths).get("team")
            if isinstance(team, dict) and isinstance(team.get("hook"), bool):
                return team["hook"]
        except Exception as exc:  # a broken config must not disable the hook silently
            logger.warning("policy: could not read team.hook: %s", exc)
        env = dict(self.environ)
        if "CLK_IN_DOCKER" not in env:
            import os

            env = {**os.environ, **env}
        return env.get("CLK_IN_DOCKER") != "1"

    # --- checks ----------------------------------------------------------

    def check(self, *, action: str, target: str) -> Verdict:
        """Judge one action on one target."""
        if action == "read":
            return self._check_path(target)
        if action == "delete":
            return self._check_delete(target)
        if action == "shell":
            return self._check_shell(target)
        # Fail closed: an action this module does not know stops and asks.
        return Verdict(allowed=False, ask=True, reason=f"unknown action: {action}")

    def _check_path(self, target: str) -> Verdict:
        if self._is_secret_path(target):
            return Verdict(allowed=False, denied=True, reason=f"refusing a secret path: {target}")
        match = _KEY_VALUE_RE.search(target)
        if match and _is_secret_name(match.group(2)):
            return Verdict(
                allowed=False,
                denied=True,
                field=match.group(2),
                reason=f"refusing a possible key value for {match.group(2)}",
            )
        return Verdict()

    def _check_shell(self, target: str) -> Verdict:
        # A shell command can carry a credential inline (an -e flag, an export).
        # Refuse the value here rather than echoing it into a log or transcript.
        match = _KEY_VALUE_RE.search(target)
        if match and _is_secret_name(match.group(2)):
            return Verdict(
                allowed=False,
                denied=True,
                field=match.group(2),
                reason=f"refusing a possible key value for {match.group(2)}",
            )
        verdict = self._check_path(target)
        if verdict.denied:
            return verdict
        why = is_destructive(target)
        if why:
            return Verdict(allowed=False, ask=True, reason=f"{why}: {target}")
        return Verdict()

    def _check_delete(self, target: str) -> Verdict:
        """Move a plain delete target to the recycle folder with a provenance line."""
        path = Path(target)
        if not path.exists():
            return Verdict(allowed=False, denied=True, reason=f"nothing to delete: {target}")
        if path.is_symlink() or not path.is_file():
            return Verdict(allowed=False, ask=True, reason=f"recycle handles files only: {target}")
        self.recycle.mkdir(parents=True, exist_ok=True)
        name = path.name
        moved = self.recycle / name
        n = 1
        while moved.exists():
            n += 1
            moved = self.recycle / f"{name}.{n}"
        try:
            shutil.move(str(path), str(moved))
        except OSError as exc:
            return Verdict(allowed=False, denied=True, reason=f"could not recycle {path}: {exc}")
        self._log_provenance(path, moved)
        return Verdict(recycled=True, moved_to=str(moved), reason=f"recycled to {moved}")

    def _log_provenance(self, source: Path, moved: Path) -> None:
        log_path = self.recycle / PROVENANCE_NAME
        line = f"{datetime.now().isoformat(timespec='seconds')} {source} -> {moved}\n"
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(line)

    @staticmethod
    def _is_secret_path(target: str) -> bool:
        lowered = target.replace("\\", "/").lower()
        if any(part.lower() in lowered for part in SECRET_PATH_PARTS):
            return True
        return lowered.endswith(".env") or "/.env" in lowered or lowered.startswith(".env")


def scan_text(text: str) -> Optional[str]:
    """Name of the first secret-looking field in ``text``, or None. Never the value."""
    match = _KEY_VALUE_RE.search(text or "")
    return match.group(2) if match and _is_secret_name(match.group(2)) else None


def policy_for_config(config: Dict[str, Any], environ: Optional[Mapping[str, str]] = None) -> Policy:
    """Build a policy whose hook default reads ``team.hook`` from ``config`` directly."""
    from .config import Paths, find_project_root

    policy = Policy(Paths(root=find_project_root()), environ=environ or {})
    team = config.get("team") if isinstance(config, dict) else None
    if isinstance(team, dict) and isinstance(team.get("hook"), bool):
        policy.environ = {**dict(policy.environ), "_CLK_HOOK": str(bool(team["hook"]))}
    return policy
