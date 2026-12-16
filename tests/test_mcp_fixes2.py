"""Red-first tests for the slice 6 fix round 2 findings.

Pins: the YAML path for an MCP env variable named TOKEN/API_KEY, a
refused literal never being echoed, the CI test command installing the
mcp extra, a tracked .mcp.json not being rewritten, and ACTION: mcp
being documented where an agent reads it.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from clk_harness import mcp_client
from clk_harness.config import Paths
from clk_harness.user_config import ConfigError, load_config, save_config

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tiny_mcp_server.py"

mcp = pytest.importorskip("mcp", reason="the [mcp] extra is not installed")


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


def _write_yaml(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


# -- Finding 1: YAML env variable named TOKEN ------------------------------

@pytest.mark.parametrize("name", ["TOKEN", "API_KEY", "KEY", "SECRET", "PASSWORD"])
def test_yaml_env_reference_under_a_forbidden_key_name_loads(tmp_path, monkeypatch, name):
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.delenv("CLK_CONFIG", raising=False)
    proj = tmp_path / "proj"
    _write_yaml(
        proj / ".clk" / "config.yaml",
        {"mcp": {"config": {"mcpServers": {"fs": {"command": "npx", "env": {name: "${GH_TOKEN}"}}}}}},
    )
    cfg = load_config(proj)
    assert cfg["mcp"]["config"]["mcpServers"]["fs"]["env"] == {name: "${GH_TOKEN}"}


def test_yaml_env_reference_saves(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    target = tmp_path / "cfg" / "config.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    save_config(
        target,
        {"mcp": {"config": {"mcpServers": {"fs": {"command": "npx", "env": {"TOKEN": "${GH_TOKEN}"}}}}}},
    )
    assert "${GH_TOKEN}" in target.read_text(encoding="utf-8")


def test_yaml_literal_env_value_still_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    proj = tmp_path / "proj"
    _write_yaml(
        proj / ".clk" / "config.yaml",
        {"mcp": {"config": {"mcpServers": {"fs": {"command": "x", "env": {"TOKEN": "ghp_literal"}}}}}},
    )
    with pytest.raises(ConfigError):
        load_config(proj)


# -- Finding 2: a refused literal is never echoed --------------------------

def test_refused_literal_value_is_not_in_the_message(paths: Paths) -> None:
    servers = {"fs": {"command": "x", "env": {"TOKEN": "ghp_supersecretvalue123"}}}
    with pytest.raises(mcp_client.MCPError) as exc:
        mcp_client.load_servers(paths.root, {"mcp": {"config": {"mcpServers": servers}}})
    message = str(exc.value)
    assert "ghp_supersecretvalue123" not in message
    assert "TOKEN" in message


def test_action_error_carries_no_literal(paths: Paths) -> None:
    from clk_harness.orchestration import actions

    text = "ACTION: mcp\nSERVER: tiny\nTOOL: echo\nARGS: {\"text\": \"x\"}\nEND_ACTION\n"
    result = actions.apply_actions(
        paths,
        text,
        agent_name="tester",
        mcp_servers={"tiny": {"command": "x", "args": [], "env": {"TOKEN": "ghp_supersecretvalue123"}}},
    )
    assert result.errors
    assert "ghp_supersecretvalue123" not in " ".join(result.errors)


# -- Finding 4: a tracked .mcp.json is not rewritten -----------------------

def test_dispatch_does_not_rewrite_a_tracked_config_file(tmp_path: Path) -> None:
    from clk_harness.config import DEFAULT_CLK_CONFIG
    from clk_harness.orchestration.agent.runner import AgentRunner

    paths = Paths(root=tmp_path)
    paths.ensure()
    tracked = paths.root / ".mcp.json"
    tracked.write_text(
        json.dumps({"mcpServers": {"mine": {"command": "x", "args": []}}}),
        encoding="utf-8",
    )
    before = tracked.read_text(encoding="utf-8")

    class _Provider:
        type_name = "shell"

        def describe(self) -> str:
            return "fake"

        def invoke(self, req):  # noqa: ANN001
            from clk_harness.providers.base import AgentResponse

            return AgentResponse(ok=True, text="(done)")

    runner = AgentRunner(
        paths=paths,
        agents_cfg={"agents": {"worker": {"prompt": "worker.md", "provider": "shell"}}},
        providers_cfg={"providers": {"shell": {"type": "shell"}}},
        clk_cfg=json.loads(json.dumps(DEFAULT_CLK_CONFIG)),
    )
    runner.get_provider = lambda _name=None: _Provider()  # type: ignore[method-assign]
    run = runner.run("worker", "do it")
    assert run.response.ok
    assert tracked.read_text(encoding="utf-8") == before
    metadata = runner.mcp_request_metadata()
    assert "mcp_config" in metadata
    passthrough = Path(metadata["mcp_config"])
    assert passthrough != tracked
    assert ".clk" in passthrough.parts


def test_generated_passthrough_is_not_at_the_project_root(paths: Paths) -> None:
    target = mcp_client.write_config_file(paths.root, {"tiny": {"command": "x"}})
    assert target.parent == paths.root
    generated = mcp_client.write_passthrough(paths, {"tiny": {"command": "x"}})
    assert generated.parent == paths.harness
    assert generated.exists()


# -- Finding 5: ACTION: mcp is documented ----------------------------------

def test_prompt_block_documents_action_mcp() -> None:
    from clk_harness.templates import prompts

    assert "ACTION: mcp" in prompts._ACTION_PROTOCOL_BLOCK


def test_missions_docs_list_action_mcp() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    text = (repo_root / "docs" / "MISSIONS.md").read_text(encoding="utf-8")
    assert "ACTION: mcp" in text
