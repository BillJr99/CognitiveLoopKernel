"""Tests for clk_harness/webui_api/files.py: path guards, zip build, _require_sha, listing.

tmp_path only; no network, no git, no model calls.
"""

from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path
from typing import AsyncIterator

import pytest
import pytest_asyncio
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

os.environ.setdefault("CLK_WORKSPACES_DIR", "/tmp/clk-workspaces-webui-test")

from clk_harness.api import app  # noqa: E402
from clk_harness.config import Paths  # noqa: E402
from clk_harness.webui_api.files import _require_sha  # noqa: E402
from clk_harness.webui_api.router import _safe_ws_file  # noqa: E402


@pytest.fixture
def ws_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point the API's workspace root at a temp dir and start with no workspaces."""
    from clk_harness import api

    root = tmp_path / "workspaces"
    monkeypatch.setattr(api, "WORKSPACES_DIR", root)
    monkeypatch.setattr(api, "WORKSPACES", {})
    return api


@pytest_asyncio.fixture
async def client(ws_env) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _create_workspace(client: AsyncClient, name: str = "ws") -> str:
    r = await client.post("/api/workspaces", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["workspace_id"]


# ---------------------------------------------------------------------------
# Path traversal / hidden-dir guards
# ---------------------------------------------------------------------------

def test_safe_ws_file_rejects_traversal(tmp_path: Path) -> None:
    paths = Paths(root=tmp_path)
    with pytest.raises(HTTPException) as exc:
        _safe_ws_file(paths, "../outside.txt")
    assert exc.value.status_code == 403
    assert exc.value.detail["error"]["code"] == "forbidden"


def test_safe_ws_file_rejects_hidden_dirs(tmp_path: Path) -> None:
    paths = Paths(root=tmp_path)
    for rel in (".clk/state.json", "node_modules/x.js", ".git/config", "__pycache__/x.pyc"):
        with pytest.raises(HTTPException) as exc:
            _safe_ws_file(paths, rel)
        assert exc.value.status_code == 403
        assert exc.value.detail["error"]["code"] == "forbidden"


def test_safe_ws_file_accepts_a_normal_path(tmp_path: Path) -> None:
    paths = Paths(root=tmp_path)
    assert _safe_ws_file(paths, "src/main.py") == (tmp_path / "src" / "main.py").resolve()


@pytest.mark.asyncio
async def test_file_endpoints_reject_traversal_and_hidden(client: AsyncClient, ws_env, tmp_path: Path) -> None:
    ws_id = await _create_workspace(client, "guards")
    root = ws_env._workspace_path(ws_id)
    (root / ".clk").mkdir(parents=True, exist_ok=True)
    (root / ".clk" / "state.json").write_text("{}\n", encoding="utf-8")
    outside = root.parent / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")

    r = await client.get(f"/api/workspaces/{ws_id}/file", params={"path": "../outside.txt"})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "forbidden"

    r = await client.get(f"/api/workspaces/{ws_id}/file", params={"path": ".clk/state.json"})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "forbidden"

    r = await client.put(f"/api/workspaces/{ws_id}/file", json={"path": "../evil.txt", "content": "x"})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "forbidden"

    r = await client.put(f"/api/workspaces/{ws_id}/file", json={"path": ".clk/evil.txt", "content": "x"})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "forbidden"

    # Nothing was written through the guards.
    assert outside.read_text(encoding="utf-8") == "secret\n"
    assert not (root.parent / "evil.txt").exists()
    assert not (root / ".clk" / "evil.txt").exists()


@pytest.mark.asyncio
async def test_file_write_then_read_round_trip(client: AsyncClient, ws_env) -> None:
    ws_id = await _create_workspace(client, "roundtrip")
    r = await client.put(
        f"/api/workspaces/{ws_id}/file",
        json={"path": "notes/hello.txt", "content": "hello\n"},
    )
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["size"] == 6

    r = await client.get(f"/api/workspaces/{ws_id}/file", params={"path": "notes/hello.txt"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["binary"] is False
    assert body["content"] == "hello\n"
    assert body["size"] == 6


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_files_lists_user_files_and_skips_hidden_and_symlinks(
    client: AsyncClient, ws_env, tmp_path: Path
) -> None:
    ws_id = await _create_workspace(client, "listing")
    root = ws_env._workspace_path(ws_id)
    (root / "b.txt").write_text("b\n", encoding="utf-8")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "c.txt").write_text("c\n", encoding="utf-8")
    (root / ".clk").mkdir()
    (root / ".clk" / "state.json").write_text("{}\n", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "x.js").write_text("x\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    (root / "link.txt").symlink_to(outside)

    r = await client.get(f"/api/workspaces/{ws_id}/files")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert [f["path"] for f in body["files"]] == ["a.txt", "b.txt", "sub/c.txt"]
    assert body["count"] == 3
    assert body["truncated"] is False
    assert all(f["size"] >= 0 for f in body["files"])


# ---------------------------------------------------------------------------
# Zip build
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_download_zip_excludes_hidden_and_symlinks(
    client: AsyncClient, ws_env, tmp_path: Path
) -> None:
    ws_id = await _create_workspace(client, "zip-ws")
    root = ws_env._workspace_path(ws_id)
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "b.txt").write_text("b\n", encoding="utf-8")
    (root / ".clk").mkdir()
    (root / ".clk" / "state.json").write_text("{}\n", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "x.js").write_text("x\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    (root / "link.txt").symlink_to(outside)

    r = await client.get(f"/api/workspaces/{ws_id}/download")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    assert "zip-ws.zip" in r.headers.get("content-disposition", "")
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert sorted(z.namelist()) == ["a.txt", "sub/b.txt"]
    assert z.read("a.txt") == b"a\n"
    assert z.read("sub/b.txt") == b"b\n"


# ---------------------------------------------------------------------------
# _require_sha
# ---------------------------------------------------------------------------

def test_require_sha_accepts_hex() -> None:
    assert _require_sha("a" * 40) == "a" * 40
    assert _require_sha("AbCdEf1234") == "AbCdEf1234"
    assert _require_sha("1234") == "1234"


@pytest.mark.parametrize("bad", ["", "abc", "g" * 40, "a" * 41, "abc-def", "0x1234"])
def test_require_sha_rejects_non_hex(bad: str) -> None:
    with pytest.raises(HTTPException) as exc:
        _require_sha(bad)
    assert exc.value.status_code == 400
    assert exc.value.detail["error"]["code"] == "invalid_sha"


@pytest.mark.asyncio
async def test_git_commit_endpoint_rejects_bad_sha(client: AsyncClient, ws_env) -> None:
    ws_id = await _create_workspace(client, "sha")
    r = await client.get(f"/api/workspaces/{ws_id}/git/commit/not-a-sha")
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_sha"
