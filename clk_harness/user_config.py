"""One YAML config for CLK (slice 1 of clk-simple-startup).

The file holds only env var NAMES for keys. Loading refuses any literal
key field or key-looking string value so a pasted secret cannot land in
config. Providers resolve `api_key_env` from the environment at call
time; a legacy `api_key` is still read by provider code but never
written by CLK.
"""

from __future__ import annotations

import os
import re
import shutil
import urllib.request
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


def _check_no_literals(node: Any, path: str, source: Path) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            dotted = f"{path}.{key}" if path else str(key)
            if str(key).lower() in _FORBIDDEN_FIELDS:
                raise ConfigError(
                    f"{source}: refusing literal key at {dotted}; "
                    "name an environment variable with api_key_env instead"
                )
            _check_no_literals(value, dotted, source)
    elif isinstance(node, (list, tuple)):
        for i, value in enumerate(node):
            _check_no_literals(value, f"{path}[{i}]", source)
    elif isinstance(node, str):
        if _KEY_LIKE.match(node) or _ENTROPY_RE.match(node):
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
    return data


def user_config_path() -> Path:
    override = os.environ.get("CLK_CONFIG")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "clk" / "config.yaml"


def project_config_path(project_root: Path) -> Path:
    return Path(project_root) / ".clk" / "config.yaml"


def load_config(project_root: Path) -> Dict[str, Any]:
    """Merge defaults < user file < project file (project wins)."""
    merged: Dict[str, Any] = {}
    merged = _deep_merge(merged, _load_file(user_config_path()))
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


def save_config(path: Path, data: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(dict(data), sort_keys=False), encoding="utf-8")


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
    """First working provider name, or None.

    Order: claude/codex/gemini CLI on PATH, then a known API key env var
    (presence only; the value is never read here), then local Ollama.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    for name, cli in _CLI_ORDER:
        if which(cli):
            return name
    for var, provider in _ENV_ORDER:
        if environ.get(var):
            return provider
    if ollama_probe(OLLAMA_URL):
        return "ollama"
    return None
