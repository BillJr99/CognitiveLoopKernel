"""bind_worktree must reach the runner wrapped by _CountingRunner."""
from pathlib import Path
from types import SimpleNamespace

from clk_harness.orchestration.overnight import _CountingRunner
from clk_harness.orchestration.scoring import bind_worktree


class _Inner:
    def __init__(self, paths):
        self.paths = paths
        self.seen = []

    def run(self, agent_name, objective, *, extra=None, dry_run=None):
        self.seen.append(self.paths)
        return SimpleNamespace(response=None)


def _paths(tmp_path: Path):
    from clk_harness.config import Paths

    return Paths(tmp_path)


def test_bind_worktree_rebinds_inner_runner(tmp_path: Path) -> None:
    orig = _paths(tmp_path / "main")
    inner = _Inner(orig)
    wrapped = _CountingRunner(inner, lambda n: None)
    wt = tmp_path / "wt"
    wt.mkdir()
    evaluator = SimpleNamespace(root=orig.root)
    with bind_worktree(wrapped, evaluator, wt):
        wrapped.run("a", "o")
        assert inner.seen[-1].root == wt
        assert wrapped.paths.root == wt
    assert inner.paths is orig
    wrapped.run("a", "o")
    assert inner.seen[-1] is orig
