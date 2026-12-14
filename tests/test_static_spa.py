"""Tests for clk_harness.static_spa: the built SPA mount and the not-built placeholder.

A fake DIST_DIR (tmp_path) is substituted for the real one, so no webui build
is needed and no file outside the test's own directory is read.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from clk_harness import static_spa  # noqa: E402


def _built_dist(tmp_path: Path) -> Path:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
    (tmp_path / "assets" / "app.js").write_text("console.log('spa')", encoding="utf-8")
    return tmp_path


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/api/health")
    async def health() -> dict:
        return {"ok": True}

    static_spa.mount_spa(app)
    return app


def test_spa_available_true_when_index_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(static_spa, "DIST_DIR", _built_dist(tmp_path))
    assert static_spa.spa_available() is True


def test_spa_available_false_without_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(static_spa, "DIST_DIR", tmp_path)
    assert static_spa.spa_available() is False


def test_built_index_served_at_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(static_spa, "DIST_DIR", _built_dist(tmp_path))
    r = TestClient(_app()).get("/")
    assert r.status_code == 200
    assert r.text == "<html>SPA</html>"


def test_unknown_client_path_returns_index_html(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(static_spa, "DIST_DIR", _built_dist(tmp_path))
    r = TestClient(_app()).get("/projects/123/settings")
    assert r.status_code == 200
    assert r.text == "<html>SPA</html>"


def test_api_routes_are_not_swallowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(static_spa, "DIST_DIR", _built_dist(tmp_path))
    client = TestClient(_app())
    ok = client.get("/api/health")
    assert ok.status_code == 200
    assert ok.json() == {"ok": True}
    missing = client.get("/api/does-not-exist")
    assert missing.status_code == 404
    assert missing.text != "<html>SPA</html>"


def test_assets_are_served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(static_spa, "DIST_DIR", _built_dist(tmp_path))
    r = TestClient(_app()).get("/assets/app.js")
    assert r.status_code == 200
    assert r.text == "console.log('spa')"


def test_not_built_serves_friendly_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(static_spa, "DIST_DIR", tmp_path)
    client = TestClient(_app())
    for path in ("/", "/projects/123"):
        r = client.get(path)
        assert r.status_code == 200
        assert "isn't built yet" in r.text
    missing = client.get("/api/does-not-exist")
    assert missing.status_code == 404
    assert "isn't built yet" not in missing.text
