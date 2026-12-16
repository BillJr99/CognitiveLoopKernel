"""Red-first tests for the slice 6 fix round 1 findings.

Each test pins one finding from the cheap review of ``ebc34beea04b``:
env entries under common key names, literal non-key env values, the
``ACTION: mcp`` refusal path, the harness wiring of configured servers,
``sys.executable`` in spawned servers, and the config file write.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from clk_harness import mcp_client
from clk_harness.config import Paths
from clk_harness.orchestration import actions

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tiny_mcp_server.py"

mcp = pytest.importorskip("mcp", reason="the [mcp] extra is not installed")


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


# -- Finding 1: env references under common key names -----------------------

def test_env_reference_under_a_forbidden_key_name_is_accepted(paths: Paths) -> None:
    """``{"TOKEN": "${GH_TOKEN}"}`` is a reference, not a literal key."""
    servers = {"fs": {"command": "npx", "env": {"TOKEN": "${GH_TOKEN}"}}}
    loaded = mcp_client.load_servers(paths.root, {"mcp": {"config": {"mcpServers": servers}}})
    assert loaded["fs"]["env"] == {"TOKEN": "${GH_TOKEN}"}


def test_action_mcp_accepts_a_forbidden_env_key_name(paths: Paths) -> None:
    """``_do_mcp`` must not run the config-wide dict-key check over servers."""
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
        mcp_servers={"tiny": {"command": sys.executable, "args": [str(FIXTURE)],
                              "env": {"TOKEN": "${GH_TOKEN}"}}},
    )
    assert not result.errors, result.errors
    assert any("hi" in output for output in result.command_outputs)


def test_server_named_after_a_forbidden_field_is_accepted(paths: Paths) -> None:
    servers = {"token": {"command": "x", "args": []}}
    loaded = mcp_client.load_servers(paths.root, {"mcp": {"config": {"mcpServers": servers}}})
    assert list(loaded) == ["token"]


# -- Finding 3: literal non-key env values ---------------------------------

def test_literal_non_key_env_value_is_refused(paths: Paths) -> None:
    servers = {"fs": {"command": "x", "env": {"DEBUG": "literal-not-a-reference"}}}
    with pytest.raises(mcp_client.MCPError, match="reference"):
        mcp_client.load_servers(paths.root, {"mcp": {"config": {"mcpServers": servers}}})


def test_empty_env_value_is_refused(paths: Paths) -> None:
    servers = {"fs": {"command": "x", "env": {"DEBUG": ""}}}
    with pytest.raises(mcp_client.MCPError, match="reference"):
        mcp_client.load_servers(paths.root, {"mcp": {"config": {"mcpServers": servers}}})


# -- Finding 2: harness wiring ---------------------------------------------

def test_action_mcp_uses_configured_servers_without_an_explicit_map(paths: Paths) -> None:
    """The production caller passes no ``mcp_servers``; the runner loads them."""
    (paths.root / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"tiny": {"command": sys.executable, "args": [str(FIXTURE)]}}}),
        encoding="utf-8",
    )
    text = (
        "ACTION: mcp\n"
        "SERVER: tiny\n"
        "TOOL: echo\n"
        "ARGS: {\"text\": \"wired\"}\n"
        "END_ACTION\n"
    )
    result = actions.apply_actions(paths, text, agent_name="tester")
    assert not result.errors, result.errors
    assert any("wired" in output for output in result.command_outputs)


def test_action_mcp_skips_when_no_servers_are_configured(paths: Paths) -> None:
    text = "ACTION: mcp\nSERVER: tiny\nTOOL: echo\nARGS: {\"text\": \"x\"}\nEND_ACTION\n"
    result = actions.apply_actions(paths, text, agent_name="tester")
    assert result.skipped
    assert not result.errors


def test_runner_passes_mcp_config_to_a_cli_provider(tmp_path: Path) -> None:
    """A dispatch wires the loaded servers into the provider request."""
    from clk_harness.config import DEFAULT_CLK_CONFIG
    from clk_harness.orchestration.agent.runner import AgentRunner

    paths = Paths(root=tmp_path)
    paths.ensure()
    (paths.root / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"tiny": {"command": "x", "args": []}}}),
        encoding="utf-8",
    )
    captured: dict = {}

    class _Provider:
        type_name = "claude"

        def describe(self) -> str:
            return "fake"

        def invoke(self, req):  # noqa: ANN001
            captured["metadata"] = req.metadata
            return AgentResponse_stub()

    def AgentResponse_stub():  # noqa: N802
        from clk_harness.providers.base import AgentResponse

        return AgentResponse(ok=True, text="(done)")

    clk_cfg = json.loads(json.dumps(DEFAULT_CLK_CONFIG))
    clk_cfg["dry_run"] = False
    clk_cfg["provider_retry"] = {"max_retries": 0, "backoff_s": 0}
    runner = AgentRunner(
        paths=paths,
        agents_cfg={"agents": {"worker": {"prompt": "worker.md", "provider": "claude"}}},
        providers_cfg={"providers": {"claude": {"type": "claude", "command": "claude"}}},
        clk_cfg=clk_cfg,
    )
    runner.get_provider = lambda _name=None: _Provider()  # type: ignore[method-assign]
    run = runner.run("worker", "do it")
    assert run.response.ok
    assert "mcp_config" in captured["metadata"]


# -- Finding 5: spawned interpreter ----------------------------------------

def test_tiny_server_spawns_with_sys_executable() -> None:
    client = mcp_client.MCPClient({"tiny": {"command": sys.executable, "args": [str(FIXTURE)]}})
    try:
        tools = client.list_tools("tiny")
    finally:
        client.close()
    assert [t["name"] for t in tools] == ["echo"]


# -- Finding 6: config file write ------------------------------------------

def test_write_config_file_creates_the_file(paths: Paths) -> None:
    target = mcp_client.write_config_file(
        paths.root, {"tiny": {"command": "python", "args": ["-V"], "env": {"TOKEN": "${GH_TOKEN}"}}}
    )
    assert target == paths.root / ".mcp.json"
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["mcpServers"]["tiny"]["env"] == {"TOKEN": "${GH_TOKEN}"}
    assert "${GH_TOKEN}" in target.read_text(encoding="utf-8")


def test_write_config_file_refuses_a_literal_value(paths: Paths) -> None:
    with pytest.raises(mcp_client.MCPError):
        mcp_client.write_config_file(
            paths.root, {"tiny": {"command": "python", "env": {"TOKEN": "sk-ant-literal"}}}
        )
    assert not (paths.root / ".mcp.json").exists()
