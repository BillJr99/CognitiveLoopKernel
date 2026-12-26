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
from typing import List, Mapping, Optional, Sequence, Union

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


def _split_lines(target: str) -> List[str]:
    """Split a raw line on unquoted newlines; a backslash-newline is a join."""
    lines: List[str] = []
    buf: List[str] = []
    quote = ""
    index = 0
    while index < len(target):
        char = target[index]
        if quote:
            buf.append(char)
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "\"'":
            quote = char
            buf.append(char)
            index += 1
            continue
        if char == "\\" and index + 1 < len(target) and target[index + 1] == "\n":
            index += 2  # an escaped newline joins the two lines
            continue
        if char == "\n":
            lines.append("".join(buf))
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    lines.append("".join(buf))
    return lines


def _segments(target: str) -> List[List[str]]:
    """Split a shell line into simple commands, honouring quotes and newlines.

    A newline is a command separator, so ``echo a<newline>rm -rf x`` is read as
    two commands and the second is judged. ``shlex`` with ``punctuation_chars``
    treats ``;|&`` as separators and keeps quotes intact, so ``echo "a; sudo b"``
    stays one command. An unparseable line yields one segment built from
    whitespace, which the unreadable-syntax rule then asks about.
    """
    out: List[List[str]] = []
    try:
        for line in _split_lines(target):
            lexer = shlex.shlex(line, posix=True, punctuation_chars=";|&")
            lexer.whitespace_split = True
            lexer.commenters = "#"
            words: List[str] = []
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


#: Options each wrapper takes as one exact token, and how many further tokens
#: each one consumes. The attached forms (``-n4``, ``-oLu``) are folded into
#: the same key by :func:`_wrapper_option`.
# ``None`` marks a known option whose meaning this module cannot read: the
# command behind it is unknown, so :func:`_strip_prefixes` refuses the line.
_WRAPPER_OPTS: Mapping[str, Mapping[str, Optional[int]]] = {
    # ``env`` and ``command`` options change what the command is or what it can
    # see, so each is marked unreadable rather than skipped.
    # Every ``env`` option but a plain NAME=value assignment changes what the
    # command can see or where it runs, so none of them can be read safely.
    "env": {
        "-i": None, "--ignore-environment": None, "-0": None, "--null": None,
        "-u": None, "--unset": None, "-C": None, "--chdir": None,
        "-S": None, "--split-string": None, "-a": None, "--argv0": None,
        "--block-signal": None, "--default-signal": None,
        "--ignore-signal": None, "--list-files-used": None,
    },
    "command": {"-p": None, "--": None},
    "nohup": {},
    "time": {"-p": None, "--portability": None, "-v": None},
    "nice": {"-n": 1, "--adjustment": 1, "-#": None},
    "ionice": {
        "-c": 1, "--class": 1, "-n": 1, "--classdata": 1,
        "-p": 1, "--pid": 1, "-u": 1, "--uid": 1, "-t": None, "--ignore": None,
        "-o": None, "--classdata-file": None,
    },
    # -i/-o/-e take one mode letter or number as a separate token.
    "stdbuf": {
        "-i": 1, "-o": 1, "-e": 1, "--input": 1, "--output": 1, "--error": 1,
    },
    "timeout": {
        "-s": 1, "--signal": 1, "-k": 1, "--kill-after": 1, "--foreground": None,
        "-v": None, "--preserve-status": None,
    },
    "setsid": {
        "-w": None, "--wait": None, "-f": None, "--fork": None, "-c": None, "--ctty": None,
    },
}


#: What :func:`_wrapper_option` reports for an option it knows but cannot read.
UNREADABLE_OPTION = object()


#: The type of what :func:`_wrapper_option` returns: an int count, the
#: [UNREADABLE_OPTION] sentinel, or None when the option is not this wrapper's.
WrapperOption = Union[int, object, None]


def _wrapper_option(arg: str, table: Mapping[str, Optional[int]]) -> WrapperOption:
    """What a wrapper option consumes, [UNREADABLE_OPTION], or None.

    An integer is how many further tokens the option takes. ``--name=value``
    carries its own value and so always takes none. A short flag may carry its
    value attached (``-n4``, ``ionice -c2``) or run together with others.
    """
    if arg.startswith("--"):
        name = arg.partition("=")[0]
        return UNREADABLE_OPTION if name in table else None
    name = arg.split("=", 1)[0]
    if name in table:
        return table[name] if table[name] is not None else UNREADABLE_OPTION
    if arg.startswith("-") and not arg.startswith("--") and len(arg) > 2:
        # One short flag with its value attached, or a cluster of them. Every
        # character must be a known flag; the rest of the token belongs to the
        # first one that takes a value.
        seen = False
        for char in arg[1:]:
            key = "-" + char
            if key not in table:
                return UNREADABLE_OPTION if seen else None
            seen = True
            if table[key] is None:
                return UNREADABLE_OPTION
            if table[key]:
                return 0
        return UNREADABLE_OPTION if seen else None
    return None


def _looks_like_duration(word: str) -> bool:
    """Whether ``word`` reads as a ``timeout`` duration, such as ``5`` or ``1m``."""
    return bool(re.fullmatch(r"\d+(?:\.\d+)?(?:s|m|h|d)?", word))


def _strip_prefixes(words: Sequence[str]) -> Optional[List[str]]:
    """Drop wrapper programs and their own options and operands.

    The program behind a wrapper is the real command, so ``timeout 5 rm -rf x``
    is judged as ``rm -rf x`` and ``nice -n 4 git push --force`` as
    ``git push --force``. Leading ``NAME=value`` words were already dropped.

    Returns None when an option belongs to a wrapper but this module cannot read
    what it means: then the program behind the wrapper is unknown.
    """
    out: List[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        head = os.path.basename(word)
        table = _WRAPPER_OPTS.get(head)
        if table is not None:
            index += 1
            while index < len(words):
                arg = words[index]
                count = _wrapper_option(arg, table)
                if count is UNREADABLE_OPTION:
                    return None
                if isinstance(count, int):
                    index += 1 + count
                    continue
                break
            # ``env`` passes NAME=value words through to the command; they are
            # its environment, not a program, so they are skipped.
            if head == "env":
                while index < len(words) and "=" in words[index] and not words[index].startswith("-"):
                    index += 1
            # ``timeout`` takes one bare duration and ``nice`` one bare
            # priority before the command. A negative number there is nice's
            # priority (``nice -5``), not an option of another wrapper.
            if head == "timeout" and index < len(words) and _looks_like_duration(words[index]):
                index += 1
            elif head == "nice" and index < len(words) and re.fullmatch(r"-\d+", words[index]):
                index += 1
            continue
        out.append(word)
        index += 1
    return out


#: Shells and interpreters that run whatever they are handed on standard input.
_INTERPRETERS = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "fish",
    "python", "python3", "perl", "ruby", "node",
})

#: Git options that take a separate value.
_GIT_VALUE_OPTS = {
    "-c", "-C", "--git-dir", "--work-tree", "--exec-path",
    "--namespace", "--super-prefix", "--config-env",
}


#: Shell keywords that may open a compound command; none of them is a program.
_LEADING_KEYWORDS = frozenset({
    "{", "!", "if", "then", "elif", "else", "while", "until", "do",
})


#: Words that open a construct whose body this module does not follow.
_OPAQUE_KEYWORDS = frozenset({"case", "select", "function", "coproc"})


def _drop_leading_keywords(words: Sequence[str]) -> List[str]:
    """Drop shell keywords from the head of a segment.

    ``{ rm -rf x; }``, ``! rm -rf x`` and ``for f in a; do rm -rf $f; done``
    name the same program as the bare line, so the keyword run in front is not
    part of it.
    """
    index = 0
    while index < len(words) and words[index] in _LEADING_KEYWORDS:
        index += 1
    return list(words[index:])


def _drop_leading_assignments(words: Sequence[str]) -> List[str]:
    """Drop ``NAME=value`` words from the leading run only.

    A word with an ``=`` after the program is that program's operand, as
    ``dd if=...`` and ``grep pattern=file`` are, so it stays.
    """
    index = 0
    while index < len(words) and "=" in words[index] and not words[index].startswith("-"):
        index += 1
    return list(words[index:])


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


def _expand_home(word: str) -> str:
    """``~``, ``~/x`` and ``$HOME``/``${HOME}`` read as this user's home folder."""
    if word in {"~", "$HOME", "${HOME}"}:
        return str(Path.home())
    for prefix in ("~/", "$HOME/", "${HOME}/"):
        if word.startswith(prefix):
            return str(Path.home() / word[len(prefix):])
    return word


def has_unreadable_syntax(target: str) -> bool:
    """Whether a line holds syntax this module cannot judge.

    Command substitution, backticks, a subshell, ``eval``, ``source``, dotting
    a file, ``xargs``, ``find -exec`` or ``-delete``, and an interpreter
    reading code from ``-c``/``-e`` all hide the real command inside a string.
    So do ``case``, ``select``, ``coproc`` and a function definition, but only
    at the head of a command: ``echo case`` is an ordinary argument.
    """
    for words in _segments(target):
        head = (_drop_leading_keywords(words) or [""])[0]
        if head in _OPAQUE_KEYWORDS or re.match(r"[^=(]+\(", head):
            return True
    if "$(" in target or "`" in target:
        return True
    if re.search(r"(^|[;&|(\s])\(", target) or re.search(r"[)&|\s]\)\s*$", target):
        return True
    lowered = target.lower()
    if re.search(r"\beval\s", lowered) or re.search(r"\bsource\s", lowered):
        return True
    # Sourcing a file runs it, and only the dot command does that: ``. setup.sh``
    # and ``. ~/x.sh`` source, while ``./gradlew`` is an ordinary program whose
    # name merely starts with a dot.
    # The sourced word must not be an option, so ``find . -name`` is a path and
    # ``. setup.sh`` is sourcing.
    if re.search(r"(^|[;&|(\s])\.\s+(?![\"']?-)[^\s;)&|]+", lowered):
        return True
    if re.search(r"\bxargs\b", lowered):
        return True
    # ``find`` only acts with these, as its own flag: a ``-name '*.py'`` value
    # that merely contains the text does not count.
    if re.search(
        r"(?:^|[|;&\s])find\s[^|;&]*?\s-(?:exec|execdir|delete|ok|okdir)(?:\s|$)", lowered
    ):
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
    # A download that reaches a shell or an interpreter by any route runs what
    # it got, and no single segment starts with the receiving command: it may be
    # two stages on, behind a tee, or handed over as a process substitution.
    for line in _split_lines(target):
        if not re.search(r"\b(curl|wget|fetch|nc|netcat)\b", line.lower()):
            continue
        if "<(" in line and re.search(
            r"(?:^|[;&|(]\s*)(sh|bash|zsh|dash|ksh|fish|python3?|perl|ruby|node)\b", line
        ):
            return "feeds a download to a shell as a process substitution"
        stages = [stage.strip() for stage in line.split("|")]
        for stage in stages[1:]:
            receivers = _strip_prefixes(stage.split())
            if not receivers:
                if any(os.path.basename(w) in _WRAPPER_OPTS for w in stage.split()):
                    return "runs a command behind a wrapper whose options cannot be read"
                continue
            run = os.path.basename(receivers[0]).lower()
            if run in _INTERPRETERS:
                return f"pipes a download into {run}"
    for raw in _segments(target):
        # Assignments are dropped before git's own options: a ``key=value``
        # operand of ``dd`` is data, not an environment assignment, so only a
        # word in the leading run counts as one.
        words = _drop_leading_assignments(_drop_leading_keywords(raw))
        # Git globals next: their values can look like assignments too.
        stripped = _strip_prefixes(_strip_git_globals(words))
        if stripped is None:
            return "runs a command behind a wrapper whose options cannot be read"
        words = stripped
        if not words:
            continue
        head = os.path.basename(words[0]).lower()
        args = words[1:]
        joined = "".join(a.lstrip("-").lower() for a in args if a.startswith("-"))
        plus_ref = any(a.startswith("+") for a in args)

        if head == "sudo":
            return "uses sudo"
        if head in {"dd"} and any(a.lower().startswith("of=/dev/") for a in args):
            return "writes straight to a device"
        if head.startswith("mkfs"):
            return "formats a filesystem"
        if head in {"chmod", "chown", "chgrp"} and ("r" in joined or "--recursive" in joined):
            roots = {"/", "~", "$HOME", "${HOME}", str(Path.home()).rstrip("/")}
            paths = [_expand_home(a) for a in args if not a.startswith("-")]
            if any(p.rstrip("/") in {r.rstrip("/") for r in roots} for p in paths):
                return f"{head} changes the root or home tree recursively"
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
                # Without --worktree the index only is restored, and nothing is
                # lost; with it, or without --staged, a file's work is discarded.
                if "--worktree" in args or "--staged" not in args:
                    if any(not a.startswith("-") for a in args):
                        return "discards work with git restore"
            elif sub == "stash":
                if any(a.lower() in {"drop", "clear"} for a in args):
                    return "discards work with git stash"
        if head == "gh" and len(args) >= 2 and args[0].lower() == "repo" and args[1].lower() == "delete":
            return "deletes a repository"
        # A git alias can name any command, so its body is unknowable here:
        # an invocation whose subcommand was set up with ``git -c alias.x=...``.
        if head == "git" and _configures_alias(target):
            return "runs a git alias"
    return ""


def _configures_alias(target: str) -> bool:
    """Whether the line sets a git alias before using it."""
    for line in _split_lines(target):
        words = shlex.split(line) if line.split() else []
        for index, word in enumerate(words[:-1]):
            if word != "-c" or not words[index + 1].lower().startswith("alias."):
                continue
            # The subcommand after it is the alias being called.
            tail = [w for w in words[index + 2:] if not w.startswith("-")]
            if tail and not tail[0].startswith(":"):
                return True
    return False


def scan_text(text: str) -> Optional[str]:
    """Name of the first secret-looking field in ``text``, or None. Never the value."""
    for match in _KEY_VALUE_RE.finditer(text or ""):
        if Policy._is_secret_field(match.group(1), match.group(2)):
            return match.group(1)
    return None
