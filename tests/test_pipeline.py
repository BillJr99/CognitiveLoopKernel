"""Pipeline tests: missing sha, faked green, cross-provider, held reviewer, delta re-review, merge rule."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from clk_harness.team.pipeline import (
    PipelineError,
    PipelineState,
    delta_range,
    holds_reason,
    may_merge,
    read_gate_log,
    read_score_log,
    review_is_delta_only,
    run_gate,
    sha_exists,
)
from clk_harness.team.routing import Provider


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    for key, value in (("user.email", "clk@example.invalid"), ("user.name", "clk")):
        _git(root, "config", key, value)
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "one")
    return root


def test_missing_sha_blocks(repo: Path) -> None:
    assert sha_exists(repo, "0" * 40) is False
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert sha_exists(repo, head) is True
    # A missing base cannot scope a review.
    with pytest.raises(PipelineError):
        delta_range(repo, "0" * 40, head)


def test_faked_green_blocks(repo: Path, tmp_path: Path) -> None:
    """A log that claims a pass but says the score disagreed still blocks."""
    log = tmp_path / "gate.log"
    log.write_text("passed\nSCORE: 0.10\n", encoding="utf-8")
    result = read_gate_log(log)
    assert result.passed is True
    # The gate passed, but the score does not beat main by the margin.
    assert may_merge(read_score_log(log) or 0.0, main_score=0.90) is False

    # A failure word in the log overrides a claimed pass.
    bad = tmp_path / "bad.log"
    bad.write_text("passed\nERROR: tests failed\n", encoding="utf-8")
    assert read_gate_log(bad).passed is False


def test_same_provider_review_blocks(repo: Path) -> None:
    providers = [
        Provider(name="a", data=("public",)),
        Provider(name="b", data=("public",)),
    ]
    state = PipelineState(card_id="c", sha="s", providers=providers, author_provider="a")
    from clk_harness.team.pipeline import choose_reviewer

    assert choose_reviewer(state) == "b"

    solo = PipelineState(card_id="c", sha="s", providers=[providers[0]], author_provider="a")
    with pytest.raises(PipelineError):
        choose_reviewer(solo)


def test_held_reviewer_card_waits(repo: Path) -> None:
    providers = [Provider(name="a"), Provider(name="b")]
    state = PipelineState(card_id="c", sha="s", providers=providers, author_provider="a")
    # With only two providers and the other one held, there is no reviewer.
    reason = holds_reason(state, {"b": "rate limited"})
    assert reason and "b" in reason
    assert holds_reason(state, {}) is None


def test_rereview_delta_range(repo: Path) -> None:
    base = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "two")
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    commits = delta_range(repo, base, head)
    assert len(commits) == 1
    assert review_is_delta_only(base, head) is True
    assert review_is_delta_only(head, head) is False


def test_merge_only_on_keep() -> None:
    assert may_merge(0.919, 0.90) is False  # inside the margin
    assert may_merge(0.92, 0.90) is True   # a tie on the margin still counts as keep
    assert may_merge(0.921, 0.90) is True
    assert may_merge(0.50, 0.90) is False


def test_run_gate_reads_the_log(repo: Path, tmp_path: Path) -> None:
    log = tmp_path / "g.log"
    ok = run_gate(repo, ["/bin/sh", "-c", "echo passed; echo 'SCORE: 0.99'"], log)
    assert ok.passed is True
    bad = run_gate(repo, ["/bin/sh", "-c", "echo ERROR: boom"], log)
    assert bad.passed is False
