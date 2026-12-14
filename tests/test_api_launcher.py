"""Unit tests for clk_harness._api_launcher env gating and the disabled start path.

No test starts a real server: the enabled path is never taken here.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from clk_harness import _api_launcher
from clk_harness._api_launcher import _truthy, api_disabled_by_env, start_api_in_background


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, False),
        ("", False),
        ("0", False),
        ("false", False),
        ("no", False),
        ("off", False),
        ("2", False),
        ("1", True),
        ("true", True),
        ("TRUE", True),
        ("yes", True),
        (" yes ", True),
        ("on", True),
        ("On", True),
    ],
)
def test_truthy(value: str | None, expected: bool) -> None:
    assert _truthy(value) is expected


def test_api_disabled_by_env_reads_clk_disable_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLK_DISABLE_API", raising=False)
    assert api_disabled_by_env() is False
    monkeypatch.setenv("CLK_DISABLE_API", "1")
    assert api_disabled_by_env() is True
    monkeypatch.setenv("CLK_DISABLE_API", "true")
    assert api_disabled_by_env() is True
    monkeypatch.setenv("CLK_DISABLE_API", "0")
    assert api_disabled_by_env() is False


class _ThreadBomb:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("start_api_in_background started a thread")

    def start(self) -> None:
        raise AssertionError("start_api_in_background started a thread")


def test_start_api_in_background_disable_true_starts_no_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_api_launcher, "threading", SimpleNamespace(Thread=_ThreadBomb))
    assert start_api_in_background(disable=True) is None


def test_start_api_in_background_env_disabled_starts_no_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_api_launcher, "threading", SimpleNamespace(Thread=_ThreadBomb))
    monkeypatch.setenv("CLK_DISABLE_API", "1")
    assert start_api_in_background() is None
