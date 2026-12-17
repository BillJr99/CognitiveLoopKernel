"""MCP client for CLK (slice 6 of clk-simple-startup).

Loads a standard ``mcpServers`` block from the project's ``.mcp.json``
and, when that file is absent, from the config's ``mcp:`` key. Servers
are started on demand for API-provider models, their tools are listed,
and ``ACTION: mcp`` blocks call them. CLI providers get the same file
passed through with their own MCP flag.

The ``mcp`` package is an optional extra (``pip install -e ".[mcp]"``);
it is imported lazily so the rest of CLK works without it. Server
``env`` entries hold ``${VAR}`` references only: a literal value is
refused, because a value must never land in config, a file or a log.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
from pathlib import Path
from typing import Any, Coroutine, Dict, List, Optional

from .user_config import ConfigError, project_config_path

MCP_CONFIG_NAME = ".mcp.json"
MCP_MISSING_MESSAGE = (
    "MCP support needs the optional 'mcp' package. Install it with "
    "pip install -e '.[mcp]' and try again."
)

# ``$VAR`` and ``${VAR}`` are both accepted references; a trailing suffix
# such as ``${VAR}:default`` is not, because the suffix is a literal value.
_ENV_REF_RE = re.compile(r"^\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_MCP_IMPORT_ERROR: Optional[str] = None


class MCPError(RuntimeError):
    """Raised for a missing extra, a refused literal, or a bad server block."""


def _ensure_mcp() -> Any:
    """Import and return the ``mcp`` package, or raise a clear error."""
    global _MCP_IMPORT_ERROR
    if _MCP_IMPORT_ERROR is None:
        try:
            import mcp  # noqa: F401
        except Exception as exc:
            _MCP_IMPORT_ERROR = str(exc)
    if _MCP_IMPORT_ERROR is not None:
        raise MCPError(f"{MCP_MISSING_MESSAGE} (import failed: {_MCP_IMPORT_ERROR})")
    import mcp

    return mcp


def check_server_env(env: Any, source: Path) -> None:
    """Refuse every non-reference value in a server ``env`` map.

    Entries must be ``$VAR`` or ``${VAR}`` references. A literal value is
    refused whatever the key is called, so a pasted secret (or any value
    CLK never read from the environment) cannot reach a spawned server.
    """
    if env is None:
        return
    if not isinstance(env, dict):
        raise MCPError(f"{source}: server env must be a mapping of variable references")
    for name, value in env.items():
        text = "" if value is None else str(value)
        match = _ENV_REF_RE.match(text)
        if not match or not (match.group(1) or match.group(2)):
            # The value is refused, so it is never echoed: only the
            # variable name reaches the message or a log.
            raise MCPError(
                f"{source}: env {name} must be a $VAR or ${{VAR}} reference, "
                "not a literal value"
            )


def _server_entries(payload: Any, source: Path) -> Dict[str, Any]:
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise MCPError(f"{source}: MCP payload must be a mapping")
    block = payload.get("mcpServers")
    if block is None:
        raise MCPError(f"{source}: MCP payload has no mcpServers block")
    if not isinstance(block, dict):
        raise MCPError(f"{source}: mcpServers must be a mapping")
    for name, spec in block.items():
        if not isinstance(spec, dict):
            raise MCPError(f"{source}: server {name} must be a mapping")
        check_server_env(spec.get("env"), source)
    return dict(block)


def load_servers(root: Path, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Return the effective ``{name: spec}`` server map.

    ``.mcp.json`` at the project root wins; without it the config's
    ``mcp:`` key is used (either ``{config: {mcpServers: ...}}`` or a
    bare ``{mcpServers: ...}``).
    """
    root = Path(root)
    cfg = cfg or {}
    config_path = root / MCP_CONFIG_NAME
    if config_path.is_file():
        try:
            payload = json.loads(config_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise MCPError(f"{config_path}: cannot parse MCP config: {exc}") from exc
        return _server_entries(payload, config_path)

    mcp_cfg = cfg.get("mcp")
    if not mcp_cfg:
        return {}
    inner = mcp_cfg.get("config") if isinstance(mcp_cfg, dict) else None
    payload = inner if inner is not None else mcp_cfg
    if payload == {}:
        return {}
    return _server_entries(payload, project_config_path(root))


def resolve_env(env: Dict[str, str]) -> Dict[str, str]:
    """Turn ``${VAR}`` references into values from the current environment.

    Only references present in ``os.environ`` are included; an unset name
    is dropped rather than passed as an empty string.
    """
    out: Dict[str, str] = {}
    for name, ref in (env or {}).items():
        match = _ENV_REF_RE.match(str(ref))
        if not match:
            continue
        var = match.group(1) or match.group(2)
        value = os.environ.get(var)
        if value is not None:
            out[name] = value
    return out


def _stdio_spec(spec: Dict[str, Any]):
    from mcp import StdioServerParameters

    args = spec.get("args")
    return StdioServerParameters(
        command=str(spec.get("command") or ""),
        args=[str(a) for a in (args or [])],
        env=resolve_env(spec.get("env") or {}),
    )


@contextlib.asynccontextmanager
async def _server_session(spec: Dict[str, Any]):
    """Start one server and yield an initialized ``ClientSession``."""
    if spec.get("type") == "http" or spec.get("url"):
        from mcp.client import streamable_http as _http

        # The SDK names this entry point ``streamable_http_client`` in
        # current releases; resolve it through the module so the import
        # happens at call time, not statically.
        factory = getattr(_http, "streamable_http_client", None) or getattr(
            _http, "streamablehttp_client"
        )
        client = factory(str(spec.get("url") or ""), headers=dict(spec.get("headers") or {}))
    else:
        from mcp import stdio_client

        client = stdio_client(_stdio_spec(spec))
    async with client as ctx:
        read, write = ctx[0], ctx[1]
        from mcp import ClientSession

        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


def _run(coro: Coroutine) -> Any:
    """Drive one async MCP session on a private loop.

    Each call owns its server process, so a fresh event loop per call
    keeps a call from outliving its own child.
    """
    return asyncio.run(coro)


def _describe_tool(tool: Any) -> Dict[str, Any]:
    return {
        "name": getattr(tool, "name", ""),
        "description": getattr(tool, "description", "") or "",
        "inputSchema": getattr(tool, "inputSchema", {}) or {},
    }


def _text(result: Any) -> str:
    parts: List[str] = []
    for content in getattr(result, "content", None) or []:
        text = getattr(content, "text", None)
        if text is not None:
            parts.append(str(text))
    return "\n".join(parts)


class MCPClient:
    """Starts configured MCP servers and lists or calls their tools."""

    def __init__(self, servers: Dict[str, Any]):
        self.servers = dict(servers or {})
        self._mcp = _ensure_mcp()

    def list_tools(self, server: str) -> List[Dict[str, Any]]:
        spec = self._spec(server)

        async def _list() -> List[Dict[str, Any]]:
            async with _server_session(spec) as session:
                return [_describe_tool(t) for t in (await session.list_tools()).tools]

        try:
            return _run(_list())
        except MCPError:
            raise
        except Exception as exc:
            raise MCPError(f"MCP server {server}: list_tools failed: {exc}") from exc

    def call_tool(self, server: str, tool: str, args: Optional[Dict[str, Any]] = None) -> str:
        spec = self._spec(server)

        async def _call() -> str:
            async with _server_session(spec) as session:
                return _text(await session.call_tool(tool, dict(args or {})))

        try:
            return _run(_call())
        except MCPError:
            raise
        except Exception as exc:
            raise MCPError(f"MCP server {server}: call {tool} failed: {exc}") from exc

    def close(self) -> None:
        """No persistent processes are held; kept for symmetry with the loops."""
        return None

    def _spec(self, server: str) -> Dict[str, Any]:
        spec = self.servers.get(server)
        if spec is None:
            raise MCPError(f"unknown MCP server: {server}")
        return spec


def write_config_file(root: Path, servers: Dict[str, Any]) -> Path:
    """Write the effective server map to ``<root>/.mcp.json``.

    Used to hand CLI providers one file. Every server ``env`` entry is a
    variable-name reference, so no value is ever written here.
    """
    target = Path(root) / MCP_CONFIG_NAME
    payload = {"mcpServers": dict(servers or {})}
    for name, spec in payload["mcpServers"].items():
        if isinstance(spec, dict):
            check_server_env(spec.get("env"), target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return target


def load_config_file(root: Path) -> Dict[str, Any]:
    """Return the server map from a written config file, validated."""
    return _server_entries(
        json.loads((Path(root) / MCP_CONFIG_NAME).read_text(encoding="utf-8")),
        Path(root) / MCP_CONFIG_NAME,
    )


def write_passthrough(root: Path, servers: Dict[str, Any]) -> Path:
    """Write the pass-through copy under ``.clk/``, never the project root.

    A tracked ``.mcp.json`` is user-owned config, so the harness reads it
    and keeps its own copy in the git-ignored harness directory.
    """
    from .config import CLK_DIR_NAME

    target = Path(root) / CLK_DIR_NAME / "mcp.json"
    payload = {"mcpServers": dict(servers or {})}
    for spec in payload["mcpServers"].values():
        if isinstance(spec, dict):
            check_server_env(spec.get("env"), target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return target


def mcp_cli_request(
    config_path: Path,
    *,
    agent: str,
    prompt: str,
    system: Optional[str] = None,
    workdir: Optional[Path] = None,
    timeout_s: int = 300,
    capabilities: Optional[List[str]] = None,
    on_progress: Any = None,
):
    """Build an :class:`AgentRequest` for a CLI provider with MCP enabled."""
    from .providers.base import AgentRequest

    return AgentRequest(
        agent=agent,
        prompt=prompt,
        system=system,
        workdir=Path(workdir) if workdir else None,
        metadata={"mcp_config": str(config_path)},
        timeout_s=timeout_s,
        on_progress=on_progress,
        capabilities=list(capabilities or []),
    )


__all__ = [
    "MCPError",
    "MCPClient",
    "MCP_MISSING_MESSAGE",
    "MCP_CONFIG_NAME",
    "check_server_env",
    "load_config_file",
    "load_servers",
    "mcp_cli_request",
    "resolve_env",
    "write_config_file",
    "write_passthrough",
    "ConfigError",
]
