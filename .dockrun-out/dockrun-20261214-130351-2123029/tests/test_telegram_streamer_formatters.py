"""Additional pure tests for the Telegram streamer and its formatters/auth helpers.

The existing tests under tests/integrations/telegram cover the main paths. This file pins the
branches they leave open: format_event's from/path/summary fallbacks and its empty event,
Coalescer's empty drain and the exact burst/window boundaries, chunk's empty and exact-limit
cases, tail's generator and zero-n edges, and load_allowlist's per-source and dedupe rules.
No network, no tmux, no model call.
"""

import asyncio

from clk_harness.integrations.telegram.auth import is_allowed, load_allowlist, _parse_ids
from clk_harness.integrations.telegram.formatters import TELEGRAM_MAX, chunk, code_block, redact_token, tail
from clk_harness.integrations.telegram.streamer import Coalescer, format_event, INTERESTING_EVENTS


# ---- format_event: the fallbacks ---------------------------------------------------------------

def test_format_event_falls_back_to_from_then_path_then_summary():
    # agent first, then from, then nothing: each is used only when the one before is absent.
    assert "· engineer" in format_event({"event": "e", "agent": "engineer"})
    assert "· relay" in format_event({"event": "e", "from": "relay"})
    # an absent timestamp reads as "[]", not "[?]": only the event name defaults.
    assert format_event({"event": "e", "agent": "", "from": ""}) == "[] e"
    # objective, then path, then summary: the first present one is the line under the head.
    assert "\n  the plan" in format_event({"event": "e", "objective": "the plan"})
    assert "\n  a/file.txt" in format_event({"event": "e", "path": "a/file.txt"})
    assert "\n  did a thing" in format_event({"event": "e", "summary": "did a thing"})
    # a later key never overrides an earlier one.
    assert "the plan" in format_event({"event": "e", "objective": "the plan", "path": "a/file.txt"})
    assert "a/file.txt" in format_event({"event": "e", "path": "a/file.txt", "summary": "did a thing"})


def test_format_event_with_no_usable_fields_is_just_the_head():
    assert format_event({}) == "[] ?"
    assert format_event({"event": "git_commit"}) == "[?] git_commit"
    # a timestamp alone still shows, with no agent or object line.
    assert format_event({"ts": "T"}) == "[T] ?"


def test_format_event_trims_the_object_line_and_keeps_the_head_short():
    long = "y" * 600
    s = format_event({"event": "e", "objective": long})
    assert "..." in s
    assert len(s) < 400


def test_interesting_events_is_the_documented_set():
    assert "error" in INTERESTING_EVENTS
    assert "subprocess_timeout" in INTERESTING_EVENTS
    assert "agent_dispatch" in INTERESTING_EVENTS


# ---- Coalescer: the boundaries the existing tests do not pin --------------------------------------

def test_drain_on_an_empty_coalescer_is_none():
    assert Coalescer().drain() is None


def test_drain_joins_the_buffered_events_with_a_blank_line():
    c = Coalescer(limit=10, window=10.0, clock=lambda: 0.0)
    c.feed({"event": "agent_dispatch", "ts": "T1"})
    c.feed({"event": "agent_response", "ts": "T2"})
    out = c.drain()
    assert out is not None
    assert out.count("\n\n") == 1
    assert "T1" in out and "T2" in out
    # drained once, so a second drain has nothing.
    assert c.drain() is None


def test_a_burst_flushes_at_the_limit_even_when_the_window_has_not_passed():
    t = [0.0]
    c = Coalescer(limit=2, window=60.0, clock=lambda: t[0])
    assert c.feed({"event": "a"}) is None
    assert c.feed({"event": "b"}) is not None
    # and the summary names the burst with the window it used.
    t[0] = 0.0
    c2 = Coalescer(limit=2, window=3.0, clock=lambda: t[0])
    c2.feed({"event": "a"})
    assert "2 events in 3s burst" in (c2.feed({"event": "b"}) or "")


def test_a_slow_feed_flushes_individually_once_the_window_passes():
    t = [0.0]
    c = Coalescer(limit=5, window=1.0, clock=lambda: t[0])
    c.feed({"event": "a", "ts": "T1"})
    t[0] = 2.0
    out = c.feed({"event": "b", "ts": "T2"})
    # the window had passed, so the first event goes out on its own, not as a burst.
    assert out is not None
    assert "burst" not in out
    assert "T1" in out


def test_limit_one_flushes_every_event_at_once():
    c = Coalescer(limit=1, window=10.0, clock=lambda: 0.0)
    assert c.feed({"event": "a"}) is not None


# ---- chunk: the empty and exact-limit edges ----------------------------------------------------

def test_chunk_empty_text_is_one_empty_part():
    assert chunk("") == [""]


def test_chunk_text_exactly_at_the_limit_is_one_part():
    text = "z" * 50
    assert chunk(text, limit=50) == [text]


def test_chunk_a_single_over_long_line_is_sliced_at_the_limit():
    text = "q" * 120
    parts = chunk(text, limit=50)
    assert parts == ["q" * 50, "q" * 50, "q" * 20]
    assert all(len(p) <= 50 for p in parts)


def test_chunk_keeps_a_line_that_ends_exactly_at_the_limit():
    # "abcd\n" is 5 chars: the newline stays with its line, so the first part is exactly the limit.
    parts = chunk("abcd\nefgh", limit=5)
    assert parts[0] == "abcd\n"
    assert "".join(parts) == "abcd\nefgh"


def test_tail_takes_the_last_n_lines_from_a_generator():
    assert tail((str(i) for i in range(10)), 3) == ["7", "8", "9"]


def test_tail_with_zero_returns_nothing():
    # the buffer pops while it is longer than n, so n=0 ends empty.
    assert tail(["a", "b", "c"], 0) == []


def test_redact_token_leaves_a_non_token_alone():
    assert redact_token("nothing to see") == "nothing to see"
    assert code_block("") == "```\n\n```"


# ---- auth: the per-source rules -----------------------------------------------------------------

def test_load_allowlist_takes_env_config_and_extra_together():
    env = {"CLK_TELEGRAM_ALLOWED_USERS": "1"}
    assert load_allowlist(config_ids=[2], extra_ids=[3], env=env) == {1, 2, 3}


def test_load_allowlist_dedupes_and_drops_bad_values():
    env = {"CLK_TELEGRAM_ALLOWED_USERS": "7, 7, bad"}
    assert load_allowlist(config_ids=["8", None, "x"], extra_ids=[7], env=env) == {7, 8}


def test_parse_ids_keeps_negative_and_strips_space():
    assert _parse_ids(" -5 , 6 ") == [-5, 6]


def test_is_allowed_requires_a_member():
    assert is_allowed(None, set()) is False
    assert is_allowed(1, set()) is False
    assert is_allowed(1, {1}) is True


def test_telegram_max_is_the_documented_cap():
    assert TELEGRAM_MAX == 4096
