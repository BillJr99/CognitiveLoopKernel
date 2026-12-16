"""MCP client tests (slice 6 of clk-simple-startup).

Covers the load order (.mcp.json before the config ``mcp:`` key), the tiny
stdio server listing and call, the ``ACTION: mcp`` block, the CLI
``--mcp-config`` pass-through, the missing-extra message, and the refusal
of literal key values in server ``env`` entries.
"""

from __future__ import annotations

import builtins
import json
from pathlib import Path

import pytest

from clk_harness import mcp_client
from clk_harness.config import Paths
from clk_harness.orchestration import actions
from clk_harness.providers.claude import ClaudeProvider

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tiny_mcp_server.py"

mcp = pytest.importorskip("mcp", reason="the [mcp] extra is not installed")


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


def test_load_order_mcp_json_beats_config(paths: Paths) -> None:
    (paths.root / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"file": {"command": "a", "args": []}}}),
        encoding="utf-8",
    )
    cfg = {"mcp": {"config": {"mcpServers": {"cfg": {"command": "b", "args": []}}}}}
    servers = mcp_client.load_servers(paths.root, cfg)
    assert list(servers) == ["file"]
    assert servers["file"] == {"command": "a", "args": []}


def test_load_order_config_used_without_mcp_json(paths: Paths) -> None:
    cfg = {"mcp": {"config": {"mcpServers": {"cfg": {"command": "b", "args": []}}}}}
    servers = mcp_client.load_servers(paths.root, cfg)
    assert list(servers) == ["cfg"]


def test_literal_key_in_env_refused(paths: Paths) -> None:
    servers = {"fs": {"command": "npx", "env": {"OPENAI_API_KEY": "sk-ant-literal"}}}
    with pytest.raises(mcp_client.MCPError, match="literal key value"):
        mcp_client.load_servers(paths.root, {"mcp": {"config": {"mcpServers": servers}}})


def test_env_var_reference_accepted(paths: Paths) -> None:
    servers = {"fs": {"command": "npx", "env": {"OPENAI_API_KEY": "${OPENAI_API_KEY}"}}}
    loaded = mcp_client.load_servers(paths.root, {"mcp": {"config": {"mcpServers": servers}}})
    assert loaded["fs"]["env"] == {"OPENAI_API_KEY": "${OPENAI_API_KEY}"}


def test_tools_listed_from_tiny_server() -> None:
    client = mcp_client.MCPClient({"tiny": {"command": "python", "args": [str(FIXTURE)]}})
    try:
        tools = client.list_tools("tiny")
    finally:
        client.close()
    assert [t["name"] for t in tools] == ["echo"]
    assert tools[0]["description"] == "Echo text"


def test_action_mcp_calls_echo(paths: Paths) -> None:
    text = (
        "ACTION: mcp\n"
        "SERVER: tiny\n"
        "TOOL: echo\n"
        "ARGS: {\"text\": \"hi\"}\n"
        "END_ACTION\n"
    )
    parsed = [a for a in actions.parse_actions(text) if a.kind == "mcp"]
    assert len(parsed) == 1
    assert parsed[0].server == "tiny"
    assert parsed[0].tool == "echo"
    assert json.loads(parsed[0].args) == {"text": "hi"}

    result = actions.apply_actions(
        paths,
        text,
        agent_name="tester",
        mcp_servers={"tiny": {"command": "python", "args": [str(FIXTURE)]}},
    )
    assert not result.errors
    assert any("echo" in output for output in result.command_outputs)
    assert any("hi" in output for output in result.command_outputs)


def test_action_mcp_rejects_literal_key_value(paths: Paths) -> None:
    text = (
        "ACTION: mcp\n"
        "SERVER: tiny\n"
        "TOOL: echo\n"
        "ARGS: {\"text\": \"hi\"}\n"
        "END_ACTION\n"
    )
    result = actions.apply_actions(
        paths,
        text,
        agent_name="tester",
        mcp_servers={"tiny": {"command": "python", "args": [], "env": {"TOKEN": "sk-ant-literal"}}},
    )
    assert result.errors
    assert "refusing literal key" in result.errors[0]


def test_cli_passthrough_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return 0, "", ""

    monkeypatch.setattr("clk_harness.providers.claude.run_streaming", fake_run)
    monkeypatch.setattr("clk_harness.providers.claude.shutil.which", lambda cmd: "/usr/bin/claude")
    provider = ClaudeProvider(name="claude", config={"command": "claude"})
    cfg_path = tmp_path / ".mcp.json"
    cfg_path.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    request = mcp_client.mcp_cli_request(
        cfg_path,
        agent="deep",
        prompt="hi",
        system=None,
        workdir=tmp_path,
        timeout_s=300,
        capabilities=[],
        on_progress=None,
    )
    provider.invoke(request)
    assert "--mcp-config" in captured["cmd"]
    assert str(cfg_path) in captured["cmd"]


def test_missing_extra_message(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "mcp" or name.startswith("mcp."):
            raise ImportError("No module named 'mcp'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr(mcp_client, "_MCP_IMPORT_ERROR", None)
    with pytest.raises(mcp_client.MCPError, match=r"pip install -e '\.\[mcp\]'|\[mcp\] extra"):
        mcp_client._ensure_mcp()
