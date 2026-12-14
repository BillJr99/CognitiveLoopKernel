"""Pure-helper tests for clk_harness/webui_api/router.py.

Covers the helpers not already exercised by tests/test_webui_api_files.py:
_safe_ws_file's empty/absolute/for_write edges, _is_probably_binary,
_mask_provider_block / _unmask_provider_block (round trip included), _read_idea
and _safe_unlink. tmp_path only; no network, no git, no model calls.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from clk_harness import env_file
from clk_harness.config import Paths
from clk_harness.webui_api.router import (
    _is_probably_binary,
    _mask_provider_block,
    _read_idea,
    _safe_unlink,
    _safe_ws_file,
    _unmask_provider_block,
)


# ---------------------------------------------------------------------------
# _safe_ws_file (edges not covered by test_webui_api_files.py)
# ---------------------------------------------------------------------------

def test_safe_ws_file_rejects_empty_or_whitespace(tmp_path: Path) -> None:
    paths = Paths(root=tmp_path)
    for rel in ("", "   ", "\t"):
        with pytest.raises(HTTPException) as exc:
            _safe_ws_file(paths, rel)
        assert exc.value.status_code == 400
        assert exc.value.detail["error"]["code"] == "invalid_path"


def test_safe_ws_file_rejects_an_absolute_path(tmp_path: Path) -> None:
    paths = Paths(root=tmp_path)
    with pytest.raises(HTTPException) as exc:
        _safe_ws_file(paths, "/etc/passwd")
    assert exc.value.status_code == 403
    assert exc.value.detail["error"]["code"] == "forbidden"


def test_safe_ws_file_write_verb_names_the_hidden_path(tmp_path: Path) -> None:
    paths = Paths(root=tmp_path)
    with pytest.raises(HTTPException) as exc:
        _safe_ws_file(paths, ".clk/state.json", for_write=True)
    assert exc.value.status_code == 403
    assert "write to" in exc.value.detail["error"]["message"]


# ---------------------------------------------------------------------------
# _is_probably_binary
# ---------------------------------------------------------------------------

def test_is_probably_binary() -> None:
    assert not _is_probably_binary(b"")
    assert not _is_probably_binary(b"hello\nworld\n")
    assert _is_probably_binary(b"abc\x00def")
    assert not _is_probably_binary(b"\xff\xfe")


# ---------------------------------------------------------------------------
# _mask_provider_block / _unmask_provider_block
# ---------------------------------------------------------------------------

def test_mask_provider_block_masks_secret_fields_without_mutating() -> None:
    providers = {
        "claude": {"api_key": "sk-secret", "model": "x", "token": "", "name": "Claude"},
        "ollama": {"endpoint": "http://localhost"},
        "notdict": 42,
    }
    masked = _mask_provider_block(providers)
    assert masked["claude"]["api_key"] == env_file.MASK_SENTINEL
    assert masked["claude"]["model"] == "x"
    assert masked["claude"]["token"] == ""          # empty values are left alone
    assert masked["claude"]["name"] == "Claude"
    assert masked["ollama"] == {"endpoint": "http://localhost"}
    assert masked["notdict"] == 42
    # The input map is not mutated.
    assert providers["claude"]["api_key"] == "sk-secret"


def test_mask_provider_block_matches_secret_substrings() -> None:
    masked = _mask_provider_block(
        {"x": {"my_secret": "s", "PASSWORD": "p", "apikey": "k", "token": "t", "note": "n"}}
    )
    for field in ("my_secret", "PASSWORD", "apikey", "token"):
        assert masked["x"][field] == env_file.MASK_SENTINEL
    assert masked["x"]["note"] == "n"


def test_unmask_provider_block_restores_masked_and_preserves_other_blocks() -> None:
    existing = {"claude": {"api_key": "sk-real", "model": "x"}, "ollama": {"endpoint": "e"}}
    incoming = {"claude": {"api_key": env_file.MASK_SENTINEL, "model": "y"}}
    out = _unmask_provider_block(incoming, existing)
    assert out["claude"]["api_key"] == "sk-real"
    assert out["claude"]["model"] == "y"
    assert out["ollama"] == {"endpoint": "e"}


def test_unmask_provider_block_falls_back_for_unknown_and_new_blocks() -> None:
    # A masked field with no stored value becomes blank.
    assert _unmask_provider_block({"claude": {"api_key": env_file.MASK_SENTINEL}}, {}) == {
        "claude": {"api_key": ""}
    }
    # A provider block the caller did not include is preserved from existing.
    assert _unmask_provider_block({}, {"ollama": {"endpoint": "e"}}) == {
        "ollama": {"endpoint": "e"}
    }
    # A new block passes through, and a non-dict block replaces the old one.
    out = _unmask_provider_block({"new": {"api_key": "plain"}, "old": 1}, {"old": {"a": 1}})
    assert out["new"] == {"api_key": "plain"}
    assert out["old"] == 1


def test_provider_mask_round_trip() -> None:
    providers = {"claude": {"api_key": "sk-real", "model": "x"}, "ollama": {"endpoint": "e"}}
    assert _unmask_provider_block(_mask_provider_block(providers), providers) == providers


# ---------------------------------------------------------------------------
# _read_idea
# ---------------------------------------------------------------------------

def test_read_idea_missing_file(tmp_path: Path) -> None:
    assert _read_idea(Paths(root=tmp_path)) == ""


def test_read_idea_prefers_title_then_idea_then_text(tmp_path: Path) -> None:
    state = tmp_path / ".clk" / "state"
    state.mkdir(parents=True)
    idea = state / "idea.json"
    idea.write_text(json.dumps({"title": "T", "idea": "I", "text": "X"}), encoding="utf-8")
    assert _read_idea(Paths(root=tmp_path)) == "T"
    idea.write_text(json.dumps({"idea": "I", "text": "X"}), encoding="utf-8")
    assert _read_idea(Paths(root=tmp_path)) == "I"
    idea.write_text(json.dumps({"text": "X"}), encoding="utf-8")
    assert _read_idea(Paths(root=tmp_path)) == "X"
    idea.write_text(json.dumps({"title": "", "idea": "", "text": ""}), encoding="utf-8")
    assert _read_idea(Paths(root=tmp_path)) == ""


def test_read_idea_tolerates_bad_json(tmp_path: Path) -> None:
    state = tmp_path / ".clk" / "state"
    state.mkdir(parents=True)
    (state / "idea.json").write_text("{not json", encoding="utf-8")
    assert _read_idea(Paths(root=tmp_path)) == ""
    (state / "idea.json").write_text(json.dumps(["a", "list"]), encoding="utf-8")
    assert _read_idea(Paths(root=tmp_path)) == ""


# ---------------------------------------------------------------------------
# _safe_unlink
# ---------------------------------------------------------------------------

def test_safe_unlink_removes_a_file(tmp_path: Path) -> None:
    p = tmp_path / "x"
    p.write_text("x", encoding="utf-8")
    _safe_unlink(str(p))
    assert not p.exists()


def test_safe_unlink_never_raises(tmp_path: Path) -> None:
    # Missing path.
    _safe_unlink(str(tmp_path / "missing"))
    # A directory (os.remove raises OSError, swallowed).
    d = tmp_path / "dir"
    d.mkdir()
    _safe_unlink(str(d))
    assert d.exists()
