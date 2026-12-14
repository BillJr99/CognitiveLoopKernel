"""Tests for the pure provider-error and 'thought' helpers in clk_harness/utils/text_extract.py."""

from __future__ import annotations

from clk_harness.utils.text_extract import classify_error, extract_thought


def test_classify_error_rate_limit_kinds() -> None:
    for error in ("Rate limit exceeded", "quota exhausted", "RATE LIMIT"):
        kind, resolution, command = classify_error(error)
        assert kind == "rate_limit"
        assert resolution
        assert command == "/provider"


def test_classify_error_timeout_kinds() -> None:
    for error in ("request timeout", "no output from provider", "operation was aborted"):
        kind, resolution, command = classify_error(error)
        assert kind == "timeout"
        assert resolution
        assert command == "/abort"


def test_classify_error_auth_kinds() -> None:
    for error in ("invalid API key", "authentication failed", "unauthorized", "forbidden"):
        kind, resolution, command = classify_error(error)
        assert kind == "auth"
        assert resolution
        assert command == "/configure"


def test_classify_error_policy_kinds() -> None:
    for error in ("No endpoints available", "guardrail restrictions", "data policy violation"):
        kind, resolution, command = classify_error(error)
        assert kind == "policy"
        assert resolution
        assert command == "/provider"


def test_classify_error_not_installed_kinds() -> None:
    for error in ("cli not found", "provider executable not found"):
        kind, resolution, command = classify_error(error)
        assert kind == "not_installed"
        assert resolution
        assert command == "/install"


def test_classify_error_other_kinds_and_empty() -> None:
    kind, resolution, command = classify_error("something unexpected broke")
    assert kind == "other"
    assert resolution
    assert command == ""
    assert classify_error("")[0] == "other"
    assert classify_error(None)[0] == "other"  # type: ignore[arg-type]


def test_classify_error_is_case_insensitive() -> None:
    assert classify_error("RATE LIMIT")[0] == "rate_limit"
    assert classify_error("Authentication FAILED")[0] == "auth"


def test_extract_thought_finds_each_marker() -> None:
    for marker in (
        "Q:",
        "Question:",
        "Hypothesis:",
        "Decision:",
        "Risk:",
        "Risks:",
        "Next:",
        "PROPOSE_ROLE:",
        "PROPOSE_WORKFLOW:",
    ):
        assert extract_thought(f"{marker} the text") == f"{marker} the text"


def test_extract_thought_returns_first_matching_line() -> None:
    text = "preamble\nNext: first\nDecision: second\n"
    assert extract_thought(text) == "Next: first"


def test_extract_thought_strips_and_truncates() -> None:
    assert extract_thought("   Decision: spaced") == "Decision: spaced"
    long = "Decision: " + "x" * 400
    out = extract_thought(long)
    assert len(out) == 240
    assert out.startswith("Decision: ")


def test_extract_thought_requires_marker_at_line_start() -> None:
    assert extract_thought("a note Decision: not at the start") == ""
    assert extract_thought("q: lowercase marker") == ""


def test_extract_thought_empty_and_marker_free_text() -> None:
    assert extract_thought("") == ""
    assert extract_thought(None) == ""  # type: ignore[arg-type]
    assert extract_thought("just some text\nnothing to mark") == ""
