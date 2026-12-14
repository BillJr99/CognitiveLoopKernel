"""Tests for private helpers in clk_harness.orchestration.response_quality."""

from clk_harness.orchestration.response_quality import (
    _action_block_balance,
    _detect_refusal,
    _missing_outputs,
    _parse_confidence,
    _parse_needs_review,
    _post_block_balance,
    _todos_block_balance,
)


def test_parse_confidence_well_formed_and_bounds():
    assert _parse_confidence("CONFIDENCE: 0.7\n") == 0.7
    assert _parse_confidence("confidence: 1.0") == 1.0
    # 0..100 scale is tolerated
    assert _parse_confidence("CONFIDENCE: 85") == 0.85
    # the regex excludes a leading minus, so a negative value is simply not parsed
    assert _parse_confidence("CONFIDENCE: -2") is None


def test_parse_confidence_missing_and_malformed():
    assert _parse_confidence("no confidence here") is None
    assert _parse_confidence("CONFIDENCE: high") is None
    assert _parse_confidence("") is None
    assert _parse_confidence(None) is None


def test_parse_needs_review_values():
    assert _parse_needs_review("NEEDS_REVIEW: true") is True
    assert _parse_needs_review("needs_review: YES") is True
    assert _parse_needs_review("NEEDS_REVIEW: 1") is True
    assert _parse_needs_review("NEEDS_REVIEW: false") is False
    assert _parse_needs_review("NEEDS_REVIEW: no") is False
    assert _parse_needs_review("NEEDS_REVIEW: 0") is False


def test_parse_needs_review_missing_or_invalid():
    assert _parse_needs_review("CONFIDENCE: 0.2") is None
    assert _parse_needs_review("NEEDS_REVIEW: maybe") is None
    assert _parse_needs_review("") is None
    assert _parse_needs_review(None) is None


def test_detect_refusal_phrases():
    assert _detect_refusal("I cannot help with that.") is True
    assert _detect_refusal("I'm sorry, but I cannot do this.") is True
    assert _detect_refusal("As an AI language model, I must decline.") is True
    assert _detect_refusal("I do not have the ability to access files.") is True
    assert _detect_refusal("I can't assist with that request.") is True


def test_detect_refusal_non_refusals():
    assert _detect_refusal("I can do this. Here is the answer.") is False
    assert _detect_refusal("I cannot reproduce the bug on my machine, but the fix is...") is True
    # "can't" without a refusal verb is not matched by the specific pattern
    assert _detect_refusal("This can't be null after init.") is False
    assert _detect_refusal("") is False
    assert _detect_refusal(None) is False


def test_action_block_balance():
    well_formed = "ACTION: write\npath: x\nEND_ACTION\n"
    assert _action_block_balance(well_formed) == 0
    assert _action_block_balance("no actions") == 0
    missing_end = "ACTION: write\npath: x\n"
    assert _action_block_balance(missing_end) == 1
    two_missing = "ACTION: write\na\nACTION: edit\nb\n"
    assert _action_block_balance(two_missing) == 2
    extra_end = "END_ACTION\n"
    assert _action_block_balance(extra_end) == 0


def test_post_block_balance():
    well_formed = "POST: finding\nPRODUCES: x\nBODY:\nhi\nEND_POST\n"
    assert _post_block_balance(well_formed) == 0
    assert _post_block_balance("plain text") == 0
    unbalanced = "POST: finding\nBODY:\nhi\n"
    assert _post_block_balance(unbalanced) == 1
    # extra END_POST with no head is ignored by the helper's head==0 guard
    assert _post_block_balance("END_POST\nEND_POST\n") == 0


def test_todos_block_balance():
    well_formed = "TODOS:\n- [ ] a\nEND_TODOS\n"
    assert _todos_block_balance(well_formed) == 0
    assert _todos_block_balance("nothing") == 0
    unbalanced = "TODOS:\n- [ ] a\n"
    assert _todos_block_balance(unbalanced) == 1
    assert _todos_block_balance("END_TODOS\n") == 0


def test_missing_outputs_detects_missing_keys():
    text = (
        "POST: finding\n"
        "PRODUCES: alpha, beta\n"
        "BODY:\n"
        "done\n"
        "END_POST\n"
    )
    assert _missing_outputs(text, ["alpha", "beta"]) == []
    assert _missing_outputs(text, ["alpha", "beta", "gamma"]) == ["gamma"]
    assert _missing_outputs("", ["alpha"]) == ["alpha"]
    # no expected outputs means nothing missing
    assert _missing_outputs("anything", []) == []
    assert _missing_outputs("anything", None) == []


def test_missing_outputs_ignores_malformed_post_blocks():
    # an EOF-terminated POST block is still parsed by the blackboard, so alpha is produced
    text = "POST: finding\nPRODUCES: alpha\nBODY:\nno end"
    assert _missing_outputs(text, ["alpha"]) == []
    assert _missing_outputs(text, ["beta"]) == ["beta"]
