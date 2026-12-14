"""Unit tests for clk_harness.tui.theme token formatting and word wrap."""

from __future__ import annotations

from clk_harness.tui.theme import _format_tokens, _word_wrap


def test_format_tokens_boundaries() -> None:
    assert _format_tokens(0) == "0"
    assert _format_tokens(999) == "999"
    assert _format_tokens(1000) == "1.0k"
    assert _format_tokens(1_500) == "1.5k"
    assert _format_tokens(1_000_000) == "1.00M"
    assert _format_tokens(1_500_000) == "1.50M"


def test_word_wrap_empty_input_is_one_blank_row() -> None:
    assert _word_wrap("", 10) == [""]


def test_word_wrap_fits_the_width() -> None:
    assert _word_wrap("aaa bbb", 7) == ["aaa bbb"]
    assert _word_wrap("alpha beta gamma", 11) == ["alpha beta", "gamma"]


def test_word_wrap_splits_a_long_url_mid_word() -> None:
    url = "http://example.com/very/long/path"
    assert _word_wrap(url, 10) == ["http://exa", "mple.com/v", "ery/long/p", "ath"]
