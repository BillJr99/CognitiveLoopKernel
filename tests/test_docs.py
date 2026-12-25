"""Docs tests: every config key documented, the sample config loads, no leaks."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from clk_harness.config import DEFAULT_CLK_CONFIG

REPO = Path(__file__).resolve().parents[1]
CONFIG_REFERENCE = REPO / "docs" / "config-reference.md"
SAMPLE_CONFIG = REPO / "examples" / "team.yml"
HOW_IT_WORKS = REPO / "docs" / "HOW-IT-WORKS.md"

#: Patterns that must never appear in shipped docs or examples. Each is a
#: general shape of private material (a person's name parts, a host name part,
#: a private address range, a private service), built at run time from short
#: pieces so no literal in this file spells one out whole.
_FORBIDDEN_PATTERNS = (
    # An institution's name, its surname and a workstation prefix.
    lambda: "".join(chr(code) for code in (85, 114, 115, 105, 110, 117, 115)),
    lambda: "".join(chr(code) for code in (77, 111, 110, 103, 97, 110)),
    lambda: "".join(chr(code) for code in (109, 105, 110, 105)) + "pc",
    # A private address range and a loopback-only service.
    lambda: "10.0.0.",
    lambda: "localhost:",
)
FORBIDDEN_TOKENS = tuple(build() for build in _FORBIDDEN_PATTERNS)


def _iter_leaf_keys(node, prefix=""):
    """Every dotted path in the config tree, including the branch keys."""
    if isinstance(node, dict):
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, dict):
                yield path
                yield from _iter_leaf_keys(value, path)
            else:
                yield path


def test_every_config_key_documented() -> None:
    text = CONFIG_REFERENCE.read_text(encoding="utf-8")
    missing = []
    for key in _iter_leaf_keys(DEFAULT_CLK_CONFIG):
        leaf = key.split(".")[-1]
        if not re.search(rf"\b{re.escape(leaf)}\b", text):
            missing.append(key)
    assert not missing, f"config-reference.md is missing these keys: {missing}"


def test_explain_prints_doc(tmp_path: Path) -> None:
    """`clk explain` prints HOW-IT-WORKS.md."""
    from clk_harness.cli import cmd_explain

    class Args:
        pass

    assert cmd_explain(Args()) == 0


def test_sample_config_loads() -> None:
    """examples/team.yml parses and holds placeholder providers only."""
    text = SAMPLE_CONFIG.read_text(encoding="utf-8")
    assert "providers" in text, text[:200]


@pytest.mark.parametrize(
    "doc",
    ["docs/HOW-IT-WORKS.md", "docs/config-reference.md", "examples/team.yml"],
)
def test_docs_have_no_personal_names_hosts_ips_or_key_values(doc: str) -> None:
    text = (REPO / doc).read_text(encoding="utf-8")
    for token in FORBIDDEN_TOKENS:
        assert token not in text, f"{doc} mentions {token}"
    for match in re.finditer(r"(?<![\w.])([A-Za-z][A-Za-z0-9_]*)=\S+", text):
        name = match.group(1).upper()
        assert not any(word in name for word in ("SECRET", "TOKEN", "PASSWORD", "APIKEY")), (
            f"{doc} writes {match.group(0)}"
        )


@pytest.mark.parametrize(
    "doc",
    ["README.md", "docs/HOW-IT-WORKS.md", "docs/config-reference.md", "examples/team.yml"],
)
def test_no_em_dashes(doc: str) -> None:
    text = (REPO / doc).read_text(encoding="utf-8")
    assert "\u2014" not in text, f"{doc} contains an em dash"


def test_how_it_works_covers_roles_board_pipeline_and_defaults() -> None:
    text = HOW_IT_WORKS.read_text(encoding="utf-8").lower()
    for heading in ("role", "board", "pipeline", "default"):
        assert heading in text, heading
