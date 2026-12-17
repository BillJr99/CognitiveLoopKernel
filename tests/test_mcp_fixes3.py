"""Red-first tests for slice 6 fix round 3 findings (H1, M1, L1)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

from clk_harness.config import DEFAULT_CLK_CONFIG, Paths
from clk_harness.orchestration import actions
from clk_harness.orchestration.agent.runner import AgentRunner
from clk_harness.user_config import ConfigError, load_config

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tiny_mcp_server.py"

mcp = pytest.importorskip("mcp", reason="the [mcp] extra is not installed")


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


def _tiny_mcp_cfg() -> dict:
    return {
        "mcp": {
            "config": {
                "mcpServers": {
                    "tiny": {
                        "command": sys.executable,
                        "args": [str(FIXTURE)],
                    }
                }
            }
        }
    }


def _make_runner(paths: Paths, clk_cfg: dict) -> AgentRunner:
    return AgentRunner(
        paths=paths,
        agents_cfg={"agents": {"worker": {"prompt": "worker.md", "provider": "shell"}}},
        providers_cfg={"providers": {"shell": {"type": "shell"}}},
        clk_cfg=clk_cfg,
    )


def test_runner_loads_mcp_servers_from_clk_cfg(paths: Paths) -> None:
    cfg = {**DEFAULT_CLK_CONFIG, **_tiny_mcp_cfg()}
    runner = _make_runner(paths, cfg)
    servers = runner.mcp_setup()
    assert "tiny" in servers
    meta = runner.mcp_request_metadata()
    assert meta.get("mcp_config") == str(paths.root / ".clk" / "mcp.json")
    assert Path(meta["mcp_config"]).is_file()
    block = runner.mcp_tools_block()
    assert "tiny.echo" in block


def test_apply_actions_loads_mcp_servers_from_clk_cfg(paths: Paths) -> None:
    cfg = {**DEFAULT_CLK_CONFIG, **_tiny_mcp_cfg()}
    text = 'ACTION: mcp\nSERVER: tiny\nTOOL: echo\nARGS: {"text": "hello"}\nEND_ACTION\n'
    result = actions.apply_actions(paths, text, agent_name="tester", clk_cfg=cfg)
    assert result.errors == []
    assert result.commands_run == ["mcp tiny.echo"]
    assert any("hello" in out for out in result.command_outputs)


def test_runner_and_actions_load_mcp_from_project_config_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.delenv("CLK_CONFIG", raising=False)
    paths = Paths(root=tmp_path / "proj")
    paths.ensure()
    (paths.root / ".clk" / "config.yaml").write_text(
        yaml.safe_dump(_tiny_mcp_cfg()), encoding="utf-8"
    )
    runner = _make_runner(paths, dict(DEFAULT_CLK_CONFIG))
    assert "tiny" in runner.mcp_setup()

    text = 'ACTION: mcp\nSERVER: tiny\nTOOL: echo\nARGS: {"text": "yaml"}\nEND_ACTION\n'
    result = actions.apply_actions(paths, text, agent_name="tester")
    assert result.errors == []
    assert any("yaml" in out for out in result.command_outputs)


def test_runner_and_actions_load_mcp_from_user_config_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_cfg = tmp_path / "user-config.yaml"
    user_cfg.write_text(yaml.safe_dump(_tiny_mcp_cfg()), encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.setenv("CLK_CONFIG", str(user_cfg))
    paths = Paths(root=tmp_path / "proj")
    paths.ensure()
    assert not (paths.root / ".clk" / "config.yaml").exists()

    runner = _make_runner(paths, dict(DEFAULT_CLK_CONFIG))
    assert "tiny" in runner.mcp_setup()

    text = 'ACTION: mcp\nSERVER: tiny\nTOOL: echo\nARGS: {"text": "user-only"}\nEND_ACTION\n'
    result = actions.apply_actions(paths, text, agent_name="tester")
    assert result.errors == []
    assert any("user-only" in out for out in result.command_outputs)


def test_runner_and_actions_fallback_when_clk_cfg_has_empty_mcp_subblock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_cfg = tmp_path / "user-config.yaml"
    user_cfg.write_text(yaml.safe_dump(_tiny_mcp_cfg()), encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.setenv("CLK_CONFIG", str(user_cfg))
    paths = Paths(root=tmp_path / "proj")
    paths.ensure()
    cfg = {**DEFAULT_CLK_CONFIG, "mcp": {"config": {}}}

    runner = _make_runner(paths, cfg)
    assert "tiny" in runner.mcp_setup()

    text = 'ACTION: mcp\nSERVER: tiny\nTOOL: echo\nARGS: {"text": "empty-subblock"}\nEND_ACTION\n'
    result = actions.apply_actions(paths, text, agent_name="tester", clk_cfg=cfg)
    assert result.errors == []
    assert any("empty-subblock" in out for out in result.command_outputs)


def test_misplaced_mcp_env_block_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.delenv("CLK_CONFIG", raising=False)
    proj = tmp_path / "proj"
    cfg_path = proj / ".clk" / "config.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        yaml.safe_dump({"mcp": {"other": {"env": {"api_key": "literal-not-a-ref"}}}}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(proj)


def test_missions_mcp_doc_has_no_em_dash() -> None:
    missions = Path(__file__).resolve().parents[1] / "docs" / "MISSIONS.md"
    mcp_lines = [
        line
        for line in missions.read_text(encoding="utf-8").splitlines()
        if "ACTION: mcp" in line
    ]
    assert mcp_lines
    for line in mcp_lines:
        assert "\u2014" not in line
