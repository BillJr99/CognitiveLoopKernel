"""Minimal stdio MCP server with one ``echo`` tool.

Run as ``python tests/fixtures/tiny_mcp_server.py`` (or with ``python -m``
from the repo root). It answers the MCP initialize / tools/list / tools/call
handshake over stdin and stdout, and nothing else. Used by tests/test_mcp.py.
"""

from __future__ import annotations

import json
import sys


def _reply(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def _tool(name: str, description: str, arguments: list[str]) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {arg: {"type": "string"} for arg in arguments},
            "required": arguments,
        },
    }


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        method = msg.get("method")
        msg_id = msg.get("id")
        if method == "initialize":
            _reply({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "tiny", "version": "0.1"},
                },
            })
        elif method == "tools/list":
            _reply({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": [_tool("echo", "Echo text", ["text"])]}})
        elif method == "tools/call":
            params = msg.get("params") or {}
            args = params.get("arguments") or {}
            _reply({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"content": [{"type": "text", "text": str(args.get("text", ""))}]},
            })
        elif msg_id is not None:
            _reply({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": "not found"}})


if __name__ == "__main__":
    main()
