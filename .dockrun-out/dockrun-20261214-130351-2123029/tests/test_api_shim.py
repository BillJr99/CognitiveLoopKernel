"""Tests for clk_harness._api_shim: the clk-api console-script import guard."""

from __future__ import annotations

import sys
from types import ModuleType

import pytest

from clk_harness import _api_shim


def test_main_prints_install_hint_and_exits_when_api_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "clk_harness.api", None)
    with pytest.raises(SystemExit) as exc:
        _api_shim.main()
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "REST API dependencies are not installed" in err
    assert "pip install 'clk-harness[api]'" in err


def test_main_delegates_to_the_real_api(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    fake = ModuleType("clk_harness.api")
    fake.main = lambda: calls.append("main")  # type: ignore[assignment]
    monkeypatch.setitem(sys.modules, "clk_harness.api", fake)
    _api_shim.main()
    assert calls == ["main"]
