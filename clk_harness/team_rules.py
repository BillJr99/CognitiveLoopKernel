"""Team rules: one rule book, linked into every worker's checkout.

The rules live at ``.clk/rules/AGENTS.md``. Each worktree gets a symlink to that
file under the name its own CLI reads, so a worker sees the same rules no matter
which tool drives it and an edit to the source reaches every worktree.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import Paths
from .templates import template_dir

RULES_DIR = "rules"
RULES_NAME = "AGENTS.md"

#: Link name per CLI. A CLI not listed here falls back to the generic name.
CLI_LINK_NAMES: Dict[str, str] = {
    "claude": "CLAUDE.md",
    "gemini": "GEMINI.md",
    "codex": "AGENTS.md",
}


def rules_path(paths: Paths) -> Path:
    return paths.clk / RULES_DIR / RULES_NAME


def write_rules(paths: Paths, *, overwrite: bool = False) -> Path:
    """Copy the shipped rule book into ``.clk/rules/AGENTS.md``."""
    target = rules_path(paths)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists() or overwrite:
        text = (template_dir() / RULES_NAME).read_text(encoding="utf-8")
        target.write_text(text, encoding="utf-8")
    return target


def link_names(cli: Optional[str]) -> List[str]:
    """Link names a CLI expects, generic name last."""
    if cli and cli.lower() in CLI_LINK_NAMES:
        specific = CLI_LINK_NAMES[cli.lower()]
        if specific == RULES_NAME:
            return [specific]
        return [specific, RULES_NAME]
    return [RULES_NAME]


def link_into_worktree(paths: Paths, worktree: Path, *, cli: Optional[str] = None) -> List[str]:
    """Symlink the rule book into ``worktree`` under each name ``cli`` reads."""
    source = write_rules(paths)
    created: List[str] = []
    for name in link_names(cli):
        link = Path(worktree) / name
        if link.is_symlink() or link.exists():
            continue
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            link.symlink_to(source)
        except OSError:
            # A filesystem without symlink support still gets a copy of the rules.
            link.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        created.append(name)
    return created


def brief_template_paths(paths: Paths) -> Dict[str, Any]:
    """Where the shipped brief template lives and where a project copy goes."""
    return {
        "shipped": template_dir() / "brief.md",
        "project": paths.clk / RULES_DIR / "brief.md",
    }
