"""Bundled prompt and workflow templates.

Materialized into ``.clk/prompts/`` and ``.clk/config/workflows/`` by
``clk init``. Kept as inline strings so the package has no external
data-file dependencies.
"""

from pathlib import Path

from .prompts import PROMPTS
from .workflows import WORKFLOWS

__all__ = ["PROMPTS", "WORKFLOWS", "AGENTS_TEMPLATE", "BRIEF_TEMPLATE", "template_dir"]


def template_dir() -> Path:
    """Directory holding the shipped markdown templates."""
    return Path(__file__).resolve().parent


AGENTS_TEMPLATE = (template_dir() / "AGENTS.md").read_text(encoding="utf-8")
BRIEF_TEMPLATE = (template_dir() / "brief.md").read_text(encoding="utf-8")
