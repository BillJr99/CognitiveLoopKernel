"""Team rules: one rule book, linked into every worker's checkout.

The rules live at ``.clk/rules/AGENTS.md``. Each worktree gets a symlink to that
file under the name its own CLI reads, so a worker sees the same rules no matter
which tool drives it and an edit to the source reaches every worktree.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .config import Paths
from .log import get_logger
from .templates import template_dir

logger = get_logger(__name__)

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


def conflicting_names(worktree: Path, cli: Optional[str] = None) -> List[str]:
    """Link names a project already owns, so it keeps its own file."""
    out: List[str] = []
    for name in link_names(cli):
        link = Path(worktree) / name
        if link.is_symlink():
            continue
        if link.exists():
            out.append(name)
    return out


def _exclude_from_git(worktree: Path, names: Sequence[str]) -> None:
    """Keep the linked rule files out of the worktree's commits.

    The links point at an absolute path outside the worktree; recording them
    would store a machine-specific target, so they go in ``info/exclude``.
    """
    git_dir = Path(worktree) / ".git"
    if git_dir.is_file():  # a linked worktree holds a pointer file
        pointer = git_dir.read_text(encoding="utf-8").strip()
        git_dir = Path(pointer.split(":", 1)[1].strip())
    if not git_dir.is_dir():
        return
    info = git_dir / "info"
    info.mkdir(parents=True, exist_ok=True)
    exclude = info / "exclude"
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    lines = [line for line in existing.splitlines() if line.strip()]
    for name in names:
        entry = f"/{name}"
        if entry not in lines:
            lines.append(entry)
    exclude.write_text("\n".join(lines) + "\n", encoding="utf-8")


def link_into_worktree(paths: Paths, worktree: Path, *, cli: Optional[str] = None) -> List[str]:
    """Symlink the rule book into ``worktree`` under each name ``cli`` reads.

    A name the project already has is left alone (see
    :func:`conflicting_names`); the caller puts the rules text in the brief
    instead. Names that are created are excluded from that worktree's git.
    """
    wt = Path(worktree)
    source = write_rules(paths)
    created: List[str] = []
    for name in link_names(cli):
        link = wt / name
        if link.is_symlink() or link.exists():
            logger.info("team_rules: %s already exists in %s, leaving it alone", name, wt)
            continue
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            link.symlink_to(source)
        except OSError:
            # A filesystem without symlink support still gets a copy of the rules.
            link.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        created.append(name)
    if created:
        _exclude_from_git(wt, created)
    return created


def brief_template_paths(paths: Paths) -> Dict[str, Any]:
    """Where the shipped brief template lives and where a project copy goes."""
    return {
        "shipped": template_dir() / "brief.md",
        "project": paths.clk / RULES_DIR / "brief.md",
    }
