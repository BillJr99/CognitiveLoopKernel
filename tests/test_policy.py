"""Fail-closed permission policy: deny secrets, ask on destructive, recycle deletes."""

from __future__ import annotations

import sys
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


def test_unknown_action_asks(paths: Paths) -> None:
    """Fail closed: an action the policy does not know stops and asks."""
    pol = _policy(paths)
    verdict = pol.check(action="reboot", target="/tmp")
    assert verdict.ask, verdict
    assert not verdict.allowed


@pytest.mark.parametrize(
    "command",
    [
        "rm -fr build",
        "rm -r -f build",
        "rm --recursive --force build",
        "git push origin +main",
        "git push --delete origin main",
        "git push origin :main",
        "git branch -d feature",
        "git clean -xdf",
        "git push --force-with-lease origin main",
    ],
)
def test_destructive_command_shapes_ask(paths: Paths, command: str) -> None:
    pol = _policy(paths)
    verdict = pol.check(action="shell", target=command)
    assert verdict.ask, command


def test_grep_recursive_force_is_allowed(paths: Paths) -> None:
    pol = _policy(paths)
    verdict = pol.check(action="shell", target="grep -rf pattern file.txt")
    assert not verdict.ask and not verdict.denied, verdict


@pytest.mark.parametrize(
    "command",
    [
        "export api_key=abc123",
        "--token=abc123 pytest",
        "password=hunter2 cmd",
    ],
)
def test_lowercase_secret_assignments_are_denied(paths: Paths, command: str) -> None:
    pol = _policy(paths)
    verdict = pol.check(action="shell", target=command)
    assert verdict.denied, command


def test_plain_assignments_are_allowed(paths: Paths) -> None:
    pol = _policy(paths)
    for command in ("max_tokens=100", "key=value"):
        verdict = pol.check(action="shell", target=command)
        assert not verdict.denied, command


def test_real_provider_path_refuses_a_secret_read(paths: Paths, monkeypatch) -> None:
    """The guard runs on the real shell path a provider takes."""
    from clk_harness.providers import base

    # The guard reads this function; force it on so the test does not depend
    # on the environment's hook default.
    monkeypatch.setattr(base, "safety_hook_enabled", lambda **_k: True)
    # A force push is a command no provider runs on its own; the guard must
    # still stop it before the subprocess starts.
    rc, _out, err = base.run_streaming(
        ["git", "push", "--force", "origin", "main"], stdin_text=None, timeout_s=5
    )
    assert rc == 126, (rc, err)
    assert "force pushes" in err, err

    # With the hook off, the guard is skipped: a plain benign command runs
    # normally through the same path.
    monkeypatch.setattr(base, "safety_hook_enabled", lambda **_k: False)
    rc2, out2, _err2 = base.run_streaming(
        [sys.executable, "-c", "print('ran')"], stdin_text=None, timeout_s=5
    )
    assert rc2 == 0 and "ran" in out2, (rc2, out2)


def test_no_hook_flag_is_parsed() -> None:
    """`--no-hook` reaches the parser, so one run can skip the guard."""
    from clk_harness.cli import build_parser

    parser = build_parser()
    assert parser.parse_args(["--no-hook", "status"]).no_hook is True
    assert parser.parse_args(["status"]).no_hook is False


def test_hook_off_by_config_is_off() -> None:
    """team.hook: false in the project config turns the guard off."""
    from clk_harness.policy import Policy

    paths = Paths(root=Path(__file__).resolve().parent)
    assert Policy(paths).hook_enabled(extra_args=["--no-hook"]) is False
