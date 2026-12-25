"""Fail-closed permission policy for worker commands.

Three outcomes, in order:

* ``denied``: a secret path or a key value. Refused outright.
* ``ask``: a destructive action, or shell syntax this module cannot read with
  confidence (command substitution, a subshell, ``eval``, ``source``,
  ``xargs``, ``find -exec``). The operator decides at a terminal; without one
  the command is refused.
* ``recycled``: a plain delete. The target moves to ``.clk/recycle/`` and a
  provenance line records what moved where.

Everything else passes. A secret value is never copied into a message, so the
verdict names the field and not its content.

What the hook sees
    Only the command line CLK itself runs: provider launches, worker starts,
    gates, git calls and card commands. It reads argv, never a prompt, so text
    such as "Set MAX_TOKEN=100" or "the .env file" in a prompt is data.
    Commands an agent CLI runs by itself are limited by that CLI's own permission
    settings and by the container, not by this hook.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Mapping, Optional, Sequence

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

#: Words that make a flag forceful or deleting.
FORCE_FLAGS = {"--force", "-f", "--delete", "-D", "--delete-branch", "--mirror"}
RM_RECURSIVE = {"-r", "-R", "--recursive"}

#: Shell syntax this module will not try to resolve. Each is asked about.
UNREADABLE = (
    "$(",
    "`",
    "eval",
    "source ",
    ".",
    "xargs",
    "find ",  # checked with -exec/-delete below
    "sh ",
    "bash ",
    "zsh ",
    "python -c",
    "perl -e",
    "ruby -e",
    "node -e",
)

#: Program prefixes stripped before the program name is read.
STRIPPED_PREFIXES = ("env", "command", "nohup", "time", "nice", "stdbuf")

#: A credential written out: a name ending in a secret word, then ``=``, then a
#: value. Case-insensitive, so ``api_key=x`` counts while ``max_tokens=7`` does
#: not; a value of only digits is never a secret.
_SECRET_SUFFIX = (
    "SECRET", "PASSWORD", "PASSWD", "PASS", "TOKEN", "APIKEY", "KEY",
    "ACCESS_KEY", "PRIVATE_KEY",
)
_KEY_VALUE_RE = re.compile(r"(?<![\w.])([A-Za-z][A-Za-z0-9_]*)\s*=\s*(\S+)", re.IGNORECASE)


def _is_secret_name(name: str) -> bool:
    """Whether ``name`` reads as a credential name.

    Only a name that ends in a secret word counts, so ``api_key`` and
    ``password`` are caught while ``max_tokens`` and ``key`` are not.
    """
    upper = name.upper().rstrip("_")
    for word in _SECRET_SUFFIX:
        target = word.strip("_")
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
        if action == "argv":
            # A launch's argv: secrets are refused, but shell syntax rules do
            # not apply because no shell is reading this line.
            return self._check_argv(target)
        # Fail closed: an action this module does not know stops and asks.
        return Verdict(allowed=False, ask=True, reason=f"unknown action: {action}")

    def _check_path(self, target: str) -> Verdict:
        if self._is_secret_path(target):
            return Verdict(
                allowed=False, denied=True, reason=f"refusing a secret path: {target}"
            )
        for match in _KEY_VALUE_RE.finditer(target):
            if self._is_secret_field(match.group(1), match.group(2)):
                return Verdict(
                    allowed=False,
                    denied=True,
                    field=match.group(1),
                    reason=f"refusing a possible key value for {match.group(1)}",
                )
        return Verdict()

    @staticmethod
    def _is_secret_field(name: str, value: str) -> bool:
        """A secret-looking name whose value is not just a number."""
        if not _is_secret_name(name):
            return False
        return not value.isdigit()

    def _check_argv(self, target: str) -> Verdict:
        """Judge a launch's program and flags, with no shell parsing."""
        verdict = self._check_path(target)
        if verdict.denied:
            return verdict
        why = is_destructive(target)
        if why:
            return Verdict(allowed=False, ask=True, reason=f"{why}: {target}")
        return Verdict()

    def _check_shell(self, target: str) -> Verdict:
        # A shell command can carry a credential inline (an export, a header).
        # Refuse the value here rather than echoing it into a log or transcript.
        verdict = self._check_path(target)
        if verdict.denied:
            return verdict
        why = is_destructive(target)
        if why:
            return Verdict(allowed=False, ask=True, reason=f"{why}: {target}")
        if has_unreadable_syntax(target):
            return Verdict(
                allowed=False,
                ask=True,
                reason=f"asks before running unreadable syntax: {target}",
            )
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


# --- tokenizing ------------------------------------------------------------

_SPLIT_TOKENS = {
    ";": "\n",
    "|": "\n",
    "&": "\n",
    "&&": "\n",
    "||": "\n",
    "\n": "\n",
}


def _segments(target: str) -> List[List[str]]:
    """Split a shell line into simple commands, honouring quotes and newlines.

    ``shlex`` with ``punctuation_chars`` treats ``;|&`` as separators but keeps
    quotes intact, so ``echo "a; sudo b"`` stays one command and a newline
    always starts another. An unparseable line yields one segment built from
    whitespace, which the unreadable-syntax rule then asks about.
    """
    try:
        lexer = shlex.shlex(target, posix=True, punctuation_chars=";|&")
        lexer.whitespace_split = True
        lexer.commenters = "#"
        words: List[str] = []
        out: List[List[str]] = []
        for token in lexer:
            if token in _SPLIT_TOKENS:
                if words:
                    out.append(words)
                words = []
                continue
            words.append(token)
        if words:
            out.append(words)
        if not out:
            raise ValueError(target)
        return out
    except ValueError:
        return [target.split()]


def _strip_prefixes(words: Sequence[str]) -> List[str]:
    """Drop ``env``, ``command``, ``nohup``, ``time`` and NAME=value pairs."""
    out: List[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        head = os.path.basename(word)
        if head in STRIPPED_PREFIXES:
            index += 1
            # These wrappers take their own flags, which carry no meaning here.
            while index < len(words) and words[index].startswith("-"):
                index += 1
            continue
        if "=" in word and not word.startswith("-"):
            index += 1
            continue
        out.append(word)
        index += 1
    return out


#: Git options that take a separate value.
_GIT_VALUE_OPTS = {
    "-c", "-C", "--git-dir", "--work-tree", "--exec-path",
    "--namespace", "--super-prefix", "--config-env",
}


def _strip_git_globals(words: Sequence[str]) -> List[str]:
    """Drop git's own ``-c``, ``-C`` and ``--git-dir`` options and their values.

    These may sit before or after the subcommand, so a configured push is still
    read as the push it runs.
    """
    out: List[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        if word in _GIT_VALUE_OPTS:
            index += 2
            continue
        out.append(word)
        index += 1
    return out


def has_unreadable_syntax(target: str) -> bool:
    """Whether a line holds syntax this module cannot judge.

    Command substitution, backticks, a subshell, ``eval``, ``source``, dotting
    a file, ``xargs``, ``find -exec`` or ``-delete``, and an interpreter
    reading code from ``-c``/``-e`` all hide the real command inside a string.
    """
    if "$(" in target or "`" in target:
        return True
    if re.search(r"(^|[;&|(\s])\(", target) or re.search(r"[)&|\s]\)\s*$", target):
        return True
    lowered = target.lower()
    if re.search(r"\beval\s", lowered) or re.search(r"\bsource\s", lowered):
        return True
    if re.search(r"(^|[;&|(\s])\.\s+\S", lowered):
        return True
    if re.search(r"\bxargs\b", lowered):
        return True
    if re.search(r"\bfind\b[^|;&]*\s-(exec|execdir|delete)\b", lowered):
        return True
    for interpreter in ("sh", "bash", "zsh", "dash", "ksh"):
        if re.search(rf"(^|[;&|(\s]){re.escape(interpreter)}\s+(-[a-z]*c[a-z]*|--?c)\b", lowered):
            return True
    for interpreter in ("python", "python3", "perl", "ruby", "node"):
        if re.search(rf"\b{re.escape(interpreter)}\d?\s+-[a-z]*c[a-z]*\b", lowered):
            return True
    return False


def is_destructive(target: str) -> str:
    """Why ``target`` is destructive, or "" when it is not.

    Programs are compared by basename and their environment assignments,
    wrappers and git globals are stripped first, so ``A=1 sudo rm -rf x`` and
    ``GIT_DIR=/g git push --force`` are read as the commands they run.
    """
    for raw in _segments(target):
        # Git globals go first: their values can look like assignments, and an
        # assignment stripper would otherwise eat the subcommand after them.
        words = _strip_prefixes(_strip_git_globals(raw))
        if not words:
            continue
        head = os.path.basename(words[0]).lower()
        args = words[1:]
        joined = "".join(a.lstrip("-").lower() for a in args if a.startswith("-"))
        plus_ref = any(a.startswith("+") for a in args)

        if head == "sudo":
            return "uses sudo"
        if head in {"rm", "unlink", "shred"}:
            recursive = "r" in joined or "R" in joined
            forceful = bool(joined) and ("f" in joined or "--force" in joined)
            if recursive and forceful:
                return "removes recursively and forcefully"
            if "--no-preserve-root" in joined:
                return "can remove the root filesystem"
        if head == "git" and args:
            args = _strip_git_globals(args)
            if not args:
                continue
            sub = os.path.basename(args[0]).lower()
            if sub == "push":
                if "f" in joined or "force" in joined or plus_ref:
                    return "force pushes"
                if "forcewithlease" in joined:
                    return "force pushes with a lease"
                if "d" in joined or "delete" in joined or "mirror" in joined or any(
                    a.startswith(":") for a in args
                ):
                    return "deletes a remote ref"
            elif sub == "reset" and "hard" in joined:
                return "rewrites history"
            elif sub == "clean" and "f" in joined and ("x" in joined or "d" in joined):
                return "cleans untracked files forcefully"
            elif sub in {"branch", "tag"} and ("d" in joined or "delete" in joined):
                return f"deletes a {sub}"
            elif sub == "checkout":
                # `-b` creates a branch; only `--` discards work.
                if "--" in args:
                    return "discards work with git checkout"
            elif sub == "restore":
                # Any path argument discards that file's working copy.
                if any(not a.startswith("-") for a in args):
                    return "discards work with git restore"
            elif sub == "stash":
                if any(a.lower() in {"drop", "clear"} for a in args):
                    return "discards work with git stash"
        if head == "gh" and len(args) >= 2 and args[0].lower() == "repo" and args[1].lower() == "delete":
            return "deletes a repository"
    return ""


def scan_text(text: str) -> Optional[str]:
    """Name of the first secret-looking field in ``text``, or None. Never the value."""
    for match in _KEY_VALUE_RE.finditer(text or ""):
        if Policy._is_secret_field(match.group(1), match.group(2)):
            return match.group(1)
    return None
