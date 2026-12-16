"""Tests for the YAML user config loader (clk_harness/user_config.py)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from clk_harness.user_config import (
    NO_PROVIDER_MESSAGE,
    ConfigError,
    detect_provider,
    load_config,
    save_config,
    write_starter,
)

STARTER = """# CLK config starter. Keys are named, never stored here.
# default_model: claude/sonnet
# providers:
#   claude: { type: cli, command: claude }
# budget: { max_usd: 5, max_iterations: 30, max_hours: 8 }
"""


def _write(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_merge_order(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLK_CONFIG", raising=False)
    user = _write(
        home / ".config" / "clk" / "config.yaml",
        {"default_model": "user/model", "budget": {"max_usd": 1, "max_hours": 2}},
    )
    proj = tmp_path / "proj"
    _write(proj / ".clk" / "config.yaml", {"budget": {"max_usd": 9}})
    cfg = load_config(proj)
    assert cfg["default_model"] == "user/model"
    assert cfg["budget"] == {"max_usd": 9, "max_hours": 2}
    # $CLK_CONFIG replaces the user file slot.
    override = _write(tmp_path / "else.yaml", {"default_model": "env/model"})
    monkeypatch.setenv("CLK_CONFIG", str(override))
    assert load_config(proj)["default_model"] == "env/model"
    assert user.is_file()


def test_literal_key_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    proj = tmp_path / "proj"
    _write(
        proj / ".clk" / "config.yaml",
        {"providers": {"anthropic": {"type": "anthropic", "api_key": "sk-ant-secretvalue123"}}},
    )
    with pytest.raises(ConfigError) as exc:
        load_config(proj)
    msg = str(exc.value)
    assert "sk-ant-secretvalue123" not in msg
    assert "api_key" in msg


def test_key_like_string_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    proj = tmp_path / "proj"
    fixture_key = "sk-" + "ant-abcdefghijklmnopqrstuvwxyz0123456789"
    _write(
        proj / ".clk" / "config.yaml",
        {"providers": {"x": {"type": "openai-compatible", "base_url": fixture_key}}},
    )
    with pytest.raises(ConfigError) as exc:
        load_config(proj)
    assert fixture_key not in str(exc.value)


def test_env_name_ok(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.delenv("CLK_CONFIG", raising=False)
    proj = tmp_path / "proj"
    _write(
        proj / ".clk" / "config.yaml",
        {"providers": {"anthropic": {"type": "anthropic", "api_key_env": "ANTHROPIC_API_KEY"}}},
    )
    cfg = load_config(proj)
    assert cfg["providers"]["anthropic"]["api_key_env"] == "ANTHROPIC_API_KEY"


def test_detect_order():
    def which(name):
        return f"/usr/bin/{name}" if name == "codex" else None

    assert detect_provider(env={}, which=which, ollama_probe=lambda url: False) == "codex"
    assert detect_provider(
        env={"OPENAI_API_KEY": "x", "ANTHROPIC_API_KEY": "y"},
        which=lambda n: None,
        ollama_probe=lambda url: False,
    ) == "anthropic"
    assert detect_provider(env={}, which=lambda n: None, ollama_probe=lambda url: True) == "ollama"
    assert detect_provider(env={}, which=lambda n: None, ollama_probe=lambda url: False) is None


def test_no_provider_message():
    assert NO_PROVIDER_MESSAGE == (
        "No provider found. Set ANTHROPIC_API_KEY in your shell, or run `/provider add`."
    )


def test_starter_written_once(tmp_path):
    target = tmp_path / "config.yaml"
    assert write_starter(target) is True
    assert target.read_text(encoding="utf-8") == STARTER
    target.write_text("custom\n", encoding="utf-8")
    assert write_starter(target) is False
    assert target.read_text(encoding="utf-8") == "custom\n"


def test_save_refuses_literal_key_and_leaves_file_untouched(tmp_path):
    target = tmp_path / "config.yaml"
    bad = {"providers": {"a": {"type": "anthropic", "api_key": "sk-ant-secretvalue123"}}}
    with pytest.raises(ConfigError) as exc:
        save_config(target, bad)
    assert "sk-ant-secretvalue123" not in str(exc.value)
    assert not target.exists()
    target.write_text("previous\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        save_config(target, bad)
    assert target.read_text(encoding="utf-8") == "previous\n"


def test_save_refuses_key_like_string(tmp_path):
    target = tmp_path / "config.yaml"
    fixture_key = "sk-" + "ant-abcdefghijklmnopqrstuvwxyz0123456789"
    bad = {"providers": {"a": {"type": "x", "base_url": fixture_key}}}
    with pytest.raises(ConfigError) as exc:
        save_config(target, bad)
    assert fixture_key not in str(exc.value)
    assert not target.exists()


def test_model_id_and_long_env_name_load(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    proj = tmp_path / "proj"
    _write(
        proj / ".clk" / "config.yaml",
        {
            "models": {"smart": {"provider": "claude", "id": "claude-3-7-sonnet-20250219-thinking"}},
            "providers": {"p": {"type": "openai-compatible", "api_key_env": "MY_LONG_ORG_CUSTOM_OPENAI_API_KEY"}},
        },
    )
    cfg = load_config(proj)
    assert cfg["models"]["smart"]["id"] == "claude-3-7-sonnet-20250219-thinking"
    assert cfg["providers"]["p"]["api_key_env"] == "MY_LONG_ORG_CUSTOM_OPENAI_API_KEY"


def test_long_mixed_token_still_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    proj = tmp_path / "proj"
    token = "aB3dE6gH9jK2mN5pQ8rS1tV4wX7yZ0aB3dE6gH9j"
    _write(proj / ".clk" / "config.yaml", {"providers": {"p": {"type": "x", "base_url": token}}})
    with pytest.raises(ConfigError) as exc:
        load_config(proj)
    assert token not in str(exc.value)


def test_env_name_key_like_value_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    proj = tmp_path / "proj"
    _write(
        proj / ".clk" / "config.yaml",
        {"providers": {"p": {"type": "anthropic", "api_key_env": "sk-ant-xxx"}}},
    )
    with pytest.raises(ConfigError) as exc:
        load_config(proj)
    assert "sk-ant-xxx" not in str(exc.value)


def test_embedded_key_like_token_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    proj = tmp_path / "proj"
    fixture_key = "sk-" + "ant-secret1234567890"
    for value in ("Bearer " + fixture_key, " " + fixture_key):
        _write(proj / ".clk" / "config.yaml", {"providers": {"p": {"type": "x", "base_url": value}}})
        with pytest.raises(ConfigError) as exc:
            load_config(proj)
        assert fixture_key not in str(exc.value)


def test_empty_config_returns_schema_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.delenv("CLK_CONFIG", raising=False)
    cfg = load_config(tmp_path / "proj")
    assert cfg["providers"] == {}
    assert cfg["models"] == {}
    assert cfg["roles"] == {}
    assert cfg["budget"] == {}
    assert cfg["mcp"] == {}


def test_normal_base_urls_are_not_key_like(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    proj = tmp_path / "proj"
    for url in ("https://api.openai.com/v1/responses", "http://127.0.0.1:8080/v1/openai/chat"):
        _write(proj / ".clk" / "config.yaml", {"providers": {"p": {"type": "x", "base_url": url}}})
        assert load_config(proj)["providers"]["p"]["base_url"] == url


def test_a_returned_config_does_not_leak_into_the_next_load(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.delenv("CLK_CONFIG", raising=False)
    cfg = load_config(tmp_path / "proj")
    cfg["providers"]["leaked"] = {"type": "x"}
    cfg["budget"]["max_usd"] = 99
    again = load_config(tmp_path / "proj")
    assert again["providers"] == {}
    assert again["budget"] == {}


def test_unusable_cli_falls_back_to_configured_api(tmp_path):
    binary = tmp_path / "claude"
    binary.write_text("#!/bin/sh\nexit 1\n")
    binary.chmod(0o755)
    assert detect_provider(
        env={"OPENAI_API_KEY": "example"},
        which=lambda name: str(binary) if name == "claude" else None,
        ollama_probe=lambda url: False,
    ) == "codex"


def test_save_preserves_comments_and_order(tmp_path):
    target = tmp_path / "config.yaml"
    write_starter(target)
    target.write_text(STARTER + "z: 1  # keep this\na: 'quoted # text'\n")
    save_config(target, {"z": 2, "a": "changed"})
    text = target.read_text()
    assert STARTER in text
    assert "# keep this" in text
    assert "# text" not in text
    assert list(yaml.safe_load(text).items()) == [("z", 2), ("a", "changed")]


def test_save_keeps_notes_with_reordered_sections(tmp_path):
    target = tmp_path / "config.yaml"
    target.write_text("# Costs\nbudget:\n  max_usd: 1  # Cap\n# Engines\nproviders: {}\n")
    save_config(target, {"providers": {}, "budget": {"max_usd": 2}})
    text = target.read_text()
    assert "# Engines\nproviders: {}\n# Costs\nbudget:" in text
    assert text.index("budget:") < text.index("# Cap")
    assert yaml.safe_load(text)["budget"]["max_usd"] == 2


@pytest.mark.parametrize("broken", ['bad: "unfinished', "bad: ["])
def test_save_replaces_malformed_yaml(tmp_path, broken):
    target = tmp_path / "config.yaml"
    target.write_text(broken)
    save_config(target, {"budget": {}})
    assert yaml.safe_load(target.read_text()) == {"budget": {}}


@pytest.mark.parametrize("method, expected", [("api_key", "codex"), ("claude.ai", "claude")])
def test_claude_status_requires_independent_login(tmp_path, method, expected):
    binary = tmp_path / "claude"
    binary.write_text(
        "#!/bin/sh\n"
        f"""echo '{{"loggedIn":true,"authMethod":"{method}"}}'\n"""
    )
    binary.chmod(0o755)
    assert detect_provider(
        env={"OPENAI_API_KEY": "example"},
        which=lambda name: str(binary) if name == "claude" else None,
    ) == expected
