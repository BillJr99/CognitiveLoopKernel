"""Team rules template, its worktree symlinks, and the brief template."""

from __future__ import annotations

from pathlib import Path

import pytest

from clk_harness.config import Paths


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


def test_rules_written_under_clk_rules(paths: Paths) -> None:
    from clk_harness.team_rules import write_rules

    target = write_rules(paths)
    assert target == paths.clk / "rules" / "AGENTS.md"
    assert target.exists()


def test_symlink_names_per_cli(paths: Paths, tmp_path: Path) -> None:
    from clk_harness import team_rules

    team_rules.write_rules(paths)
    # A CLI gets its own name plus the generic one; a CLI that already reads
    # AGENTS.md gets only that.
    wt = tmp_path / "wt-claude"
    wt.mkdir()
    assert team_rules.link_into_worktree(paths, wt, cli="claude") == ["CLAUDE.md", "AGENTS.md"]
    assert (wt / "CLAUDE.md").is_symlink()

    wt2 = tmp_path / "wt-gemini"
    wt2.mkdir()
    assert team_rules.link_into_worktree(paths, wt2, cli="gemini") == ["GEMINI.md", "AGENTS.md"]

    wt3 = tmp_path / "wt-codex"
    wt3.mkdir()
    assert team_rules.link_into_worktree(paths, wt3, cli="codex") == ["AGENTS.md"]

    wt4 = tmp_path / "wt-generic"
    wt4.mkdir()
    assert team_rules.link_into_worktree(paths, wt4, cli="other") == ["AGENTS.md"]



def test_template_has_no_personal_names(paths: Paths) -> None:
    from clk_harness.templates import AGENTS_TEMPLATE, BRIEF_TEMPLATE

    # General shapes of private material, built from character codes so this
    # file carries none of them whole.
    institution = "".join(chr(c) for c in (85, 114, 115, 105, 110, 117, 115))
    surname = "".join(chr(c) for c in (77, 111, 110, 103, 97, 110))
    workstation = "".join(chr(c) for c in (109, 105, 110, 105)) + "pc"
    for token in (institution, surname, workstation, "10.0.0.", "herdr pane"):
        assert token not in AGENTS_TEMPLATE, token
        assert token not in BRIEF_TEMPLATE, token

def test_two_style_blocks_present(paths: Paths) -> None:
    from clk_harness.templates import AGENTS_TEMPLATE

    assert "terse" in AGENTS_TEMPLATE.lower()
    assert "smallest change" in AGENTS_TEMPLATE.lower()


def test_brief_template_has_one_slice_sections(paths: Paths) -> None:
    from clk_harness.templates import BRIEF_TEMPLATE

    for heading in ("Target", "Change", "Acceptance"):
        assert heading in BRIEF_TEMPLATE, heading


def test_existing_rule_file_is_reported_not_overwritten(paths: Paths, tmp_path: Path) -> None:
    from clk_harness import team_rules

    team_rules.write_rules(paths)
    wt = tmp_path / "wt-existing"
    wt.mkdir()
    (wt / "CLAUDE.md").write_text("# the project's own rules\n", encoding="utf-8")
    names = team_rules.link_into_worktree(paths, wt, cli="claude")
    assert "CLAUDE.md" not in names
    assert (wt / "CLAUDE.md").read_text(encoding="utf-8") == "# the project's own rules\n"
    # The caller learns which name already exists so the brief can carry rules.
    assert team_rules.conflicting_names(wt, "claude") == ["CLAUDE.md"]


def test_linked_names_are_excluded_from_git(paths: Paths, tmp_path: Path) -> None:
    import subprocess

    from clk_harness import team_rules

    team_rules.write_rules(paths)
    wt = tmp_path / "wt-exclude"
    wt.mkdir()
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    for key, value in (("user.email", "clk@example.invalid"), ("user.name", "clk")):
        subprocess.run(["git", "-C", str(wt), "config", key, value], check=True)
    (wt / "tracked.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "base"], check=True)

    team_rules.link_into_worktree(paths, wt, cli="claude")
    status = subprocess.run(
        ["git", "-C", str(wt), "status", "--short"], capture_output=True, text=True, check=True
    )
    assert status.stdout.strip() == "", status.stdout
