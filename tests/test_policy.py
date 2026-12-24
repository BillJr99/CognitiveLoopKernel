"""Fail-closed permission policy: deny secrets, ask on destructive, recycle deletes."""

from __future__ import annotations

from pathlib import Path

import pytest

from clk_harness.config import Paths


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


def _policy(paths: Paths):
    from clk_harness import policy

    return policy.Policy(paths)


@pytest.mark.parametrize(
    "path",
    [".env", ".ssh/id_rsa", ".aws/credentials", "~/.config/gh/hosts.yml"],
)
def test_secret_path_denied(paths: Paths, path: str) -> None:
    pol = _policy(paths)
    verdict = pol.check(action="read", target=path)
    assert verdict.denied, path
    # The refusal must not echo a credential, only the field or path name.
    assert "BEGIN" not in verdict.reason
    assert path.split("/")[-1] in verdict.reason


def test_force_push_asks(paths: Paths) -> None:
    pol = _policy(paths)
    verdict = pol.check(action="shell", target="git push --force origin main")
    assert verdict.ask, verdict


def test_sudo_asks(paths: Paths) -> None:
    pol = _policy(paths)
    verdict = pol.check(action="shell", target="sudo apt install git")
    assert verdict.ask, verdict


def test_delete_moves_to_recycle_with_log_line(paths: Paths) -> None:
    pol = _policy(paths)
    victim = paths.root / "build" / "out.txt"
    victim.parent.mkdir(parents=True, exist_ok=True)
    victim.write_text("stale\n", encoding="utf-8")
    verdict = pol.check(action="delete", target=str(victim))
    assert verdict.recycled, verdict
    assert not victim.exists()
    recycled = paths.clk / "recycle" / victim.name
    assert recycled.exists()
    log_lines = (paths.clk / "recycle" / "PROVENANCE.log").read_text(encoding="utf-8").splitlines()
    assert any(victim.name in line for line in log_lines), log_lines


def test_hook_off_with_flag(paths: Paths) -> None:
    from clk_harness import policy

    pol = policy.Policy(paths, environ={})
    assert pol.hook_enabled() is True
    assert pol.hook_enabled(extra_args=["--no-hook"]) is False


def test_hook_off_with_config(paths: Paths, tmp_path: Path) -> None:
    from clk_harness import policy

    cfg = paths.config / "clk.config.json"
    cfg.write_text('{"team": {"hook": false}}\n', encoding="utf-8")
    pol = policy.Policy(paths, environ={})
    assert pol.hook_enabled() is False


def test_shell_command_is_allowed_when_benign(paths: Paths) -> None:
    pol = _policy(paths)
    verdict = pol.check(action="shell", target="pytest tests -q")
    assert not verdict.denied and not verdict.ask


def test_key_value_in_target_is_denied(paths: Paths) -> None:
    pol = _policy(paths)
    verdict = pol.check(action="shell", target="OPENAI_API_KEY=sk-live-abcdef pytest")
    assert verdict.denied, verdict
    assert verdict.field == "OPENAI_API_KEY"
    assert "sk-live-abcdef" not in verdict.reason
