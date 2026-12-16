"""Tests for the experiment tracking API."""

import subprocess
from pathlib import Path

import pytest

from clk_harness.experiments import ExperimentsAPI
from clk_harness.git_ops import _ensure_local_identity, init_repo


@pytest.fixture(autouse=True)
def _seed_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seed ``tmp_path`` as a git repo on main with one commit.

    Every experiment test operates on a real repo: main branch exists and
    has an initial commit, so ``git worktree add -b`` can start branches.
    """
    init_repo(tmp_path)
    _ensure_local_identity(tmp_path)
    (tmp_path / "README.md").write_text("# Test Repo\n")
    api = ExperimentsAPI(tmp_path)
    api._run_git(["add", "README.md"])
    api._run_git(["commit", "-m", "Initial commit"])


def test_start_creates_branch_and_worktree(tmp_path: Path) -> None:
    """Start creates an experiment branch and worktree under .clk/."""
    api = ExperimentsAPI(tmp_path)
    exp = api.start("test-slug")

    assert exp.n == "001"
    assert exp.branch == "exp/001-test-slug"
    assert exp.worktree == tmp_path / ".clk" / "worktrees" / "exp-001-test-slug"
    assert exp.worktree.exists()

    # The branch exists in the repo.
    result = api._run_git(["branch", "--list", "exp/001-test-slug"])
    assert "exp/001-test-slug" in result


def test_numbering_increments(tmp_path: Path) -> None:
    """Experiment numbers increment correctly."""
    api = ExperimentsAPI(tmp_path)

    exp1 = api.start("first")
    assert exp1.n == "001"

    exp2 = api.start("second")
    assert exp2.n == "002"

    exp3 = api.start("third")
    assert exp3.n == "003"


def test_keep_merges_and_tags(tmp_path: Path) -> None:
    """Keep merges the experiment into main and creates keep/<n> tag."""
    api = ExperimentsAPI(tmp_path)
    exp = api.start("test-slug")

    # Add a file to the experiment worktree and commit it.
    test_file = exp.worktree / "test.txt"
    test_file.write_text("experiment content")
    api._run_git(["add", "test.txt"], cwd=exp.worktree)
    api._run_git(["commit", "-m", "Add test file"], cwd=exp.worktree)

    # Keep the experiment.
    api.keep(exp.n, 0.8, "Good result")

    # Check the merge happened: main and the experiment worktree share HEAD.
    main_head = api._run_git(["rev-parse", "HEAD"], cwd=tmp_path).strip()
    exp_head = api._run_git(["rev-parse", "HEAD"], cwd=exp.worktree).strip()
    assert main_head == exp_head

    # Check the keep tag exists.
    result = api._run_git(["tag", "-l", "keep/001"])
    assert "keep/001" in result


def test_discard_tags_and_keeps_branch(tmp_path: Path) -> None:
    """Discard creates a discard/<n> tag, removes the worktree, keeps branch."""
    api = ExperimentsAPI(tmp_path)
    exp = api.start("test-slug")

    api.discard(exp.n, 0.2, "Bad result")

    # Worktree is removed on discard.
    assert not exp.worktree.exists()

    # discard tag exists.
    result = api._run_git(["tag", "-l", "discard/001"])
    assert "discard/001" in result

    # Branch still exists (never deleted).
    result = api._run_git(["branch", "--list", "exp/001-test-slug"])
    assert "exp/001-test-slug" in result


def test_never_deletes_branch(tmp_path: Path) -> None:
    """Branches are never deleted after keep or discard."""
    api = ExperimentsAPI(tmp_path)

    exp1 = api.start("first")
    exp2 = api.start("second")
    exp3 = api.start("third")

    api.keep(exp1.n, 0.9, "Excellent")
    api.discard(exp2.n, 0.1, "Terrible")
    api.keep(exp3.n, 0.7, "Good")

    # All three branches still present.
    branches = [
        api._branch_name(line)
        for line in api._run_git(["branch", "--list"]).splitlines()
    ]
    exp_branches = [b for b in branches if b.startswith("exp/")]
    assert len(exp_branches) == 3


def test_main_untouched_on_discard(tmp_path: Path) -> None:
    """Main branch is not changed by discard."""
    api = ExperimentsAPI(tmp_path)

    # Add something to main first and capture its HEAD.
    main_file = tmp_path / "main.txt"
    main_file.write_text("main content")
    api._run_git(["add", "main.txt"])
    api._run_git(["commit", "-m", "Main commit"])
    main_before = api._run_git(["rev-parse", "HEAD"], cwd=tmp_path).strip()

    # Create and discard an experiment.
    exp = api.start("test-slip")
    api.discard(exp.n, 0.3, "Not good")

    # Main should be unchanged.
    main_after = api._run_git(["rev-parse", "HEAD"], cwd=tmp_path).strip()
    assert main_before == main_after


def test_history_lists_outcomes_scores(tmp_path: Path) -> None:
    """History lists all experiments with outcomes and scores."""
    api = ExperimentsAPI(tmp_path)

    exp1 = api.start("first")
    api.keep(exp1.n, 0.8, "Good result")

    exp2 = api.start("second")
    api.discard(exp2.n, 0.2, "Bad result")

    api.start("third")  # stays open

    history = api.history()

    assert len(history) == 3

    kept = next(h for h in history if h["n"] == "001")
    assert kept["outcome"] == "keep"
    assert kept["score"] == 0.8
    assert kept["reason"] == "Good result"
    assert kept["sha"]  # resolved to a commit SHA

    discarded = next(h for h in history if h["n"] == "002")
    assert discarded["outcome"] == "discard"
    assert discarded["score"] == 0.2
    assert discarded["reason"] == "Bad result"
    assert discarded["sha"]

    open_exp = next(h for h in history if h["n"] == "003")
    assert open_exp["outcome"] == "open"
    assert open_exp["score"] is None
    assert open_exp["reason"] is None
    assert open_exp["sha"]


def test_checkout_readonly_path(tmp_path: Path) -> None:
    """Checkout returns a detached read-only worktree for viewing."""
    api = ExperimentsAPI(tmp_path)
    exp = api.start("test-slug")

    # Add content to the experiment worktree and commit.
    test_file = exp.worktree / "content.txt"
    test_file.write_text("experiment data")
    api._run_git(["add", "content.txt"], cwd=exp.worktree)
    api._run_git(["commit", "-m", "Add content"], cwd=exp.worktree)

    # checkout returns a different detached worktree.
    checkout_path = api.checkout(exp.n)

    assert checkout_path != exp.worktree
    assert checkout_path.exists()
    assert (checkout_path / "content.txt").exists()
    assert (checkout_path / "content.txt").read_text() == "experiment data"

    # The detached worktree is on a detached HEAD (no symbolic ref).
    result = api._run_git(["symbolic-ref", "HEAD"], cwd=checkout_path, check=False)
    assert result.strip() == ""


def test_checkout_twice_refreshes_worktree(tmp_path: Path) -> None:
    """H1: a second checkout reuses the detached worktree and sees new commits."""
    api = ExperimentsAPI(tmp_path)
    exp = api.start("test-slug")
    first = api.checkout(exp.n)

    (exp.worktree / "later.txt").write_text("later")
    api._run_git(["add", "later.txt"], cwd=exp.worktree)
    api._run_git(["commit", "-m", "Later"], cwd=exp.worktree)

    second = api.checkout(exp.n)
    assert second == first
    assert (second / "later.txt").read_text() == "later"


def test_discard_dirty_worktree_is_clean(tmp_path: Path) -> None:
    """M1: discarding a dirty worktree succeeds and leaves no partial state."""
    api = ExperimentsAPI(tmp_path)
    exp = api.start("test-slug")
    (exp.worktree / "dirty.txt").write_text("uncommitted")

    api.discard(exp.n, 0.1, "dirty")

    assert not exp.worktree.exists()
    assert "discard/001" in api._run_git(["tag", "-l", "discard/001"])
    assert [h["outcome"] for h in api.history()] == ["discard"]


def test_keep_or_discard_rejects_decided_experiment(tmp_path: Path) -> None:
    """M2: an experiment with a keep or discard tag cannot be decided again."""
    api = ExperimentsAPI(tmp_path)
    kept = api.start("a")
    api.keep(kept.n, 0.9, "good")
    with pytest.raises(ValueError):
        api.discard(kept.n, 0.1, "changed mind")
    with pytest.raises(ValueError):
        api.keep(kept.n, 0.9, "again")

    dropped = api.start("b")
    api.discard(dropped.n, 0.1, "bad")
    with pytest.raises(ValueError):
        api.keep(dropped.n, 0.9, "changed mind")
    with pytest.raises(ValueError):
        api.discard(dropped.n, 0.1, "again")

    assert len(api.history()) == 2


def test_read_outcome_skips_blank_and_bad_lines(tmp_path: Path) -> None:
    """M3: blank or malformed JSONL lines do not hide later outcomes."""
    api = ExperimentsAPI(tmp_path)
    exp = api.start("test-slug")
    api.discard(exp.n, 0.3, "meh")
    text = api.experiments_jsonl.read_text()
    api.experiments_jsonl.write_text("\n{not json\n\n" + text)

    assert api._read_outcome(exp.n) == (0.3, "meh")


def test_checkout_unregistered_directory_does_not_detach_the_project(
    tmp_path: Path,
) -> None:
    """High: an existing but unregistered directory must never be detached in place.

    ``checkout`` refreshes a view with ``git checkout --detach`` run inside that
    directory. A plain directory has no worktree metadata of its own, so Git walks up,
    discovers the enclosing project, and detaches its main checkout. The checkout must
    verify the path is a registered worktree before refreshing it.
    """
    api = ExperimentsAPI(tmp_path)
    exp = api.start("test-slug")

    # A stray directory sitting where a refreshed view would go.
    stray = api.worktrees_dir / f"checkout-{exp.n}-detached"
    stray.mkdir(parents=True)
    (stray / "notes.txt").write_text("not a worktree")

    before = api._run_git(["symbolic-ref", "--short", "HEAD"], cwd=tmp_path)

    with pytest.raises(subprocess.CalledProcessError):
        api.checkout(exp.n)

    after = api._run_git(["symbolic-ref", "--short", "HEAD"], cwd=tmp_path)
    assert after == before, "the project checkout was left detached"
    assert (stray / "notes.txt").read_text() == "not a worktree"


def test_read_outcome_skips_non_object_records(tmp_path: Path) -> None:
    """Medium: a decoded value that is not an object must not crash ``record.get``."""
    api = ExperimentsAPI(tmp_path)
    exp = api.start("test-slug")
    api.discard(exp.n, 0.4, "ok")
    text = api.experiments_jsonl.read_text()
    api.experiments_jsonl.write_text("null\n[1, 2]\n\"a string\"\n" + text)

    assert api._read_outcome(exp.n) == (0.4, "ok")
