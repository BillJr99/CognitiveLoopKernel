"""One YAML config for CLK (slice 1 of clk-simple-startup).

The file holds only env var NAMES for keys. Loading refuses any literal
key field or key-looking string value so a pasted secret cannot land in
config. Providers resolve `api_key_env` from the environment at call
time; a legacy `api_key` is still read by provider code but never
written by CLK.
"""

from __future__ import annotations

import copy
import json
import math as _math
import os
import re
import shutil
import subprocess
import urllib.request
from collections import Counter as _Counter
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

import yaml

NO_PROVIDER_MESSAGE = (
    "No provider found. Set ANTHROPIC_API_KEY in your shell, or run `/provider add`."
)

STARTER_TEXT = """# CLK config starter. Keys are named, never stored here.
# default_model: claude/sonnet
# providers:
#   claude: { type: cli, command: claude }
# budget: { max_usd: 5, max_iterations: 30, max_hours: 8 }
"""

_FORBIDDEN_FIELDS = {"api_key", "key", "token", "secret", "password"}
_KEY_LIKE = re.compile(
    r"^(sk-|sk-ant-|AIza|gh[pousr]_|xox)"
)
_ENTROPY_RE = re.compile(r"^[A-Za-z0-9_\-]{32,}$")

_CLI_ORDER = (("claude", "claude"), ("codex", "codex"), ("gemini", "gemini"))
_ENV_ORDER = (
    ("ANTHROPIC_API_KEY", "anthropic"),
    ("OPENAI_API_KEY", "codex"),
    ("OPENROUTER_API_KEY", "openrouter"),
    ("GEMINI_API_KEY", "gemini"),
)
OLLAMA_URL = "http://localhost:11434"


class ConfigError(ValueError):
    """Raised when a config file holds a literal key or a malformed value."""


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_KEY_PARTS_RE = re.compile(r"sk-ant-[A-Za-z0-9_-]*")


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counter = _Counter(text)
    return -sum((c / len(text)) * _math.log2(c / len(text)) for c in counter.values())


def _key_like_value(value: str, key: str | None = None, path: str = "") -> bool:
    is_env_name = key is not None and key.endswith("_env") and bool(_ENV_NAME_RE.match(value))
    # Per-token key-like check: refuse if any whitespace-split token matches key-like or embedded pattern.
    for token in value.split():
        if _KEY_LIKE.match(token):
            return True
        # Embedded token such as Bearer sk-ant-... (KEY_LIKE already matches second token)
        if _KEY_PARTS_RE.search(token):
            return True
    # 32+ char arbitrary token with high entropy and mixed alphanumerics. Only a token that is one
    # unbroken run of [A-Za-z0-9_-] is considered: a URL, a path or prose carries ':', '/', '.' or
    # spaces and is never a bare key. Exempt genuine env-name values for *_env keys.
    if is_env_name:
        return False
    for token in value.split():
        if not _ENTROPY_RE.match(token):
            continue
        # Brief: "mixed letters+digits AND Shannon entropy >= 3.5".
        has_digit = any(ch.isdigit() for ch in token)
        has_letter = any(ch.isalpha() for ch in token)
        # A model id ('claude-3-7-sonnet-20250219-thinking') is hyphen-separated into many parts.
        identifier_like = len(re.split(r"[-_]", token)) >= 4
        if has_digit and has_letter and _shannon_entropy(token) >= 3.5 and not identifier_like:
            return True
    return False


def _mcp_env_path(path: str) -> bool:
    """True for a server ``env`` map inside ``mcp``.

    Its keys are environment variable *names* (``TOKEN``, ``API_KEY``),
    not credential fields, and its values are ``${VAR}`` references
    checked by :func:`clk_harness.mcp_client.check_server_env`. Only a
    map under ``mcp`` and named ``env`` is skipped, so every other
    credential-shaped key is still refused.
    """
    parts = [part.lower() for part in path.split(".")] if path else []
    return (
        (len(parts) == 4 and parts[0] == "mcp" and parts[1] == "mcpservers" and parts[3] == "env")
        or (
            len(parts) == 5
            and parts[0] == "mcp"
            and parts[1] == "config"
            and parts[2] == "mcpservers"
            and parts[4] == "env"
        )
    )


def _check_mcp_env(data: Dict[str, Any], source: Path) -> None:
    """Refuse a literal value in any ``mcp`` server ``env`` entry.

    The forbidden-field walk skips an ``env`` map, because its keys are
    variable names; the value rule is the one :mod:`clk_harness.mcp_client`
    enforces, applied here so the YAML path cannot hold a literal either.
    """
    mcp = data.get("mcp")
    if not isinstance(mcp, dict):
        return
    inner = mcp.get("config")
    block: Any = inner if isinstance(inner, dict) else mcp
    servers = block.get("mcpServers")
    if not isinstance(servers, dict):
        return
    from .mcp_client import MCPError, check_server_env

    for name, spec in servers.items():
        if isinstance(spec, dict):
            try:
                check_server_env(spec.get("env"), source)
            except MCPError as exc:
                raise ConfigError(str(exc)) from exc


def _check_no_literals(node: Any, path: str, source: Path, key: str | None = None) -> None:
    if isinstance(node, dict):
        if _mcp_env_path(path):
            # An ``env`` map is validated by _check_mcp_env; its keys are
            # variable names, not credential fields.
            return
        for k, value in node.items():
            dotted = f"{path}.{k}" if path else str(k)
            if str(k).lower() in _FORBIDDEN_FIELDS:
                raise ConfigError(
                    f"{source}: refusing literal key at {dotted}; "
                    "name an environment variable with api_key_env instead"
                )
            _check_no_literals(value, dotted, source, key=str(k))
    elif isinstance(node, (list, tuple)):
        for i, value in enumerate(node):
            _check_no_literals(value, f"{path}[{i}]", source)
    elif isinstance(node, str):
        if _key_like_value(node, key, path):
            raise ConfigError(
                f"{source}: refusing key-like value at {path}; "
                "name an environment variable with api_key_env instead"
            )


def _load_file(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    _check_no_literals(data, "", path)
    _check_mcp_env(data, path)
    return data


def user_config_path(environ: Optional[Mapping[str, str]] = None) -> Path:
    env = os.environ if environ is None else environ
    override = env.get("CLK_CONFIG")
    if override:
        return Path(override).expanduser()
    home = env.get("HOME") or str(Path.home())
    return Path(home) / ".config" / "clk" / "config.yaml"


def project_config_path(project_root: Path) -> Path:
    return Path(project_root) / ".clk" / "config.yaml"


_DEFAULTS: Dict[str, Any] = {"providers": {}, "models": {}, "roles": {}, "budget": {}, "mcp": {}}


def load_config(
    project_root: Path, environ: Optional[Mapping[str, str]] = None
) -> Dict[str, Any]:
    """Merge defaults < user file < project file (project wins)."""
    merged: Dict[str, Any] = copy.deepcopy(_DEFAULTS)
    merged = _deep_merge(merged, _load_file(user_config_path(environ)))
    merged = _deep_merge(merged, _load_file(project_config_path(project_root)))
    return merged


def write_starter(path: Path) -> bool:
    """Write the commented starter file only when none exists yet."""
    target = Path(path)
    if target.exists():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(STARTER_TEXT, encoding="utf-8")
    return True


def _yaml_notes(source: str) -> tuple[dict[tuple[str, ...], int], list[tuple[int, str]]]:
    """Index mapping keys and comments outside quoted and block scalars."""
    keys: dict[tuple[str, ...], int] = {}
    notes = []
    parents: list[tuple[int, str]] = []
    end = 0
    key = False
    for token in yaml.scan(source):
        mark = token.start_mark
        for line in source[end:mark.index].splitlines(keepends=True):
            if line.lstrip().startswith("#"):
                notes.append((source.count("\n", 0, end), line.strip()))
            end += len(line)
        if key and isinstance(token, yaml.tokens.ScalarToken):
            while parents and parents[-1][0] >= mark.column:
                parents.pop()
            parents.append((mark.column, token.value))
            keys[tuple(name for _, name in parents)] = mark.line
        key = isinstance(token, yaml.tokens.KeyToken)
        end = token.end_mark.index
    return keys, notes


def _restore_notes(source: str, text: str) -> str:
    try:
        old, notes = _yaml_notes(source)
    except yaml.YAMLError:
        # An explicit save can repair a file with an unfinished scalar.
        return text
    if not notes:
        return text
    new, _ = _yaml_notes(text)
    lines = text.splitlines(keepends=True)
    before: dict[int, list[str]] = {}
    for line, note in notes:
        # Inline notes belong to this key, standalone notes to the next one.
        path = next((path for path, row in old.items() if row >= line), ())
        row = new.get(path, 0)
        indent = len(lines[row]) - len(lines[row].lstrip())
        before.setdefault(row, []).append(" " * indent + note + "\n")
    for row in sorted(before, reverse=True):
        lines[row:row] = before[row]
    return "".join(lines)


def save_config(path: Path, data: Mapping[str, Any]) -> None:
    target = Path(path)
    _check_no_literals(dict(data), "", target)
    _check_mcp_env(dict(data), target)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(dict(data), sort_keys=False)
    if target.is_file():
        text = _restore_notes(target.read_text(encoding="utf-8"), text)
    target.write_text(text, encoding="utf-8")


def _ollama_reachable(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def detect_provider(
    env: Optional[Mapping[str, str]] = None,
    which: Callable[[str], Optional[str]] = shutil.which,
    ollama_probe: Callable[[str], bool] = _ollama_reachable,
) -> Optional[str]:
    """Return the first provider candidate in CLI, API, local order."""
    choice = detect_provider_choice(env, which, ollama_probe)
    return choice[0] if choice else None


def detect_provider_choice(
    env: Optional[Mapping[str, str]] = None,
    which: Callable[[str], Optional[str]] = shutil.which,
    ollama_probe: Callable[[str], bool] = _ollama_reachable,
) -> Optional[tuple[str, Optional[str]]]:
    """Return the candidate and its API variable name, if applicable."""
    environ = os.environ if env is None else env
    fallback = next(((name, var) for var, name in _ENV_ORDER if environ.get(var)), None)
    for name, cli in _CLI_ORDER:
        binary = which(cli)
        if not binary:
            continue
        # Check login only when there is an API alternative. Discard status
        # output after checking whether Claude has an independent login.
        if fallback:
            args = {"claude": ["auth", "status"], "codex": ["login", "status"]}.get(name, ["--version"])
            try:
                result = subprocess.run(
                    [binary, *args], stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE if name == "claude" else subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=3, check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if result.returncode:
                continue
            if name == "claude":
                try:
                    status = json.loads(result.stdout)
                except ValueError:
                    continue
                if not isinstance(status, dict) or status.get("loggedIn") is not True:
                    continue
                method = str(status.get("authMethod", "")).lower().replace("-", "_")
                if method in {"api_key", "apikey"} or (not method and status.get("apiKeySource")):
                    continue
        return name, None
    if fallback:
        return fallback
    if ollama_probe(OLLAMA_URL):
        return "ollama", None
    return None
