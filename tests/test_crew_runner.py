"""Tests for the parallel crew runner (s09): split, launch, merge, conflict fallback.

Real git repos in tmp_path; the launcher and backend are fakes, so no tmux, pi, gh, docker,
network or model call. The fake launcher commits one file per slice and writes the DONE marker.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from clk_harness.config import Paths
from clk_harness.orchestration.crew import runner
from clk_harness.orchestration.crew.backends import Backend, BackendHandle

GIT = shutil.which("git") is not None


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if out.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {out.stderr}")
    return out.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    if not GIT:
        pytest.skip("git needed")
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "base")
    return root


def _paths(repo: Path) -> Paths:
    return Paths(root=repo)


def _plan_file(paths: Paths) -> Path:
    return paths.state / "crew" / "plan.json"


def _write_plan(paths: Paths, slices: list) -> None:
    path = _plan_file(paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"slices": slices}), encoding="utf-8")


class FakeBackend(Backend):
    kind = "fake"

    def __init__(self) -> None:
        self.handles: dict = {}

    def available(self) -> bool:
        return True

    def spawn(self, task_id, cmd, cwd, env=None) -> BackendHandle:  # noqa: ANN001
        handle = BackendHandle(kind=self.kind, task_id=task_id)
        self.handles[task_id] = handle
        return handle

    def alive(self, handle) -> bool:  # noqa: ANN001
        return False

    def send_text(self, handle, text) -> None:  # noqa: ANN001
        pass

    def capture_tail(self, handle) -> str:  # noqa: ANN001
        return ""

    def kill(self, handle) -> None:  # noqa: ANN001
        pass


class FakeLauncher:
    """Commits one file per slice and writes the DONE marker, tracking concurrency."""

    kind = "fake"

    def __init__(self, repo: Path, paths: Paths, *, delay: float = 0.0) -> None:
        self.repo = repo
        self.paths = paths
        self.delay = delay
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()

    def command_for(self, task):  # noqa: ANN001
        return ["python", "-c", "pass"]

    def launch(self, task, *, backend, paths=None, brief_path=None, policy=None):  # noqa: ANN001
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        handle = backend.spawn(task.id, ["python", "-c", "pass"], task.worktree, {})
        try:
            if self.delay:
                time.sleep(self.delay)
            wt = Path(task.worktree)
            (wt / f"{task.id}.txt").write_text(task.id + "\n", encoding="utf-8")
            _git(wt, "add", ".")
            _git(wt, "commit", "-m", f"crew {task.id}")
            (self.paths.state / "crew" / task.id / "DONE").write_text("done\n", encoding="utf-8")
        finally:
            with self.lock:
                self.active -= 1
        return handle


def _runner(repo: Path, paths: Paths, launcher, **kw) -> runner.CrewRunner:  # noqa: ANN001
    return runner.CrewRunner(
        paths, None, launcher=launcher, backend=kw.pop("backend", FakeBackend()),
        gauntlet=kw.pop("gauntlet", lambda wt: []), **kw,
    )


@pytest.mark.skipif(not GIT, reason="git needed")
def test_disjoint_slices_run_parallel_and_merge(repo: Path) -> None:
    paths = _paths(repo)
    launcher = FakeLauncher(repo, paths, delay=0.05)
    r = _runner(repo, paths, launcher, max_parallel=2)
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["a.txt"]},
        {"id": "beta", "objective": "beta", "files": ["b.txt"]},
    ])
    out = r.maybe_run()
    assert launcher.max_active == 2
    assert out == ["merged", "merged"]
    # both branches are merged into the main line, in slice order
    log = _git(repo, "log", "--oneline")
    assert "[crew] alpha" in log and "[crew] beta" in log
    assert (repo / "alpha.txt").read_text() == "alpha\n"
    assert (repo / "beta.txt").read_text() == "beta\n"


@pytest.mark.skipif(not GIT, reason="git needed")
def test_overlapping_files_fall_back_single(repo: Path) -> None:
    paths = _paths(repo)
    launcher = FakeLauncher(repo, paths)
    r = _runner(repo, paths, launcher)
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["same.txt"]},
        {"id": "beta", "objective": "beta", "files": ["same.txt"]},
    ])
    assert r.maybe_run() is None
    assert launcher.max_active == 0
    assert not (repo / "same.txt").exists()


@pytest.mark.skipif(not GIT, reason="git needed")
def test_conflict_triggers_one_repair_then_serial(repo: Path) -> None:
    paths = _paths(repo)

    class ConflictingLauncher(FakeLauncher):
        def launch(self, task, *, backend, paths=None, brief_path=None, policy=None):  # noqa: ANN001
            if task.id == "beta":
                handle = backend.spawn(task.id, ["python", "-c", "pass"], task.worktree, {})
                wt = Path(task.worktree)
                (wt / "alpha.txt").write_text("beta\n", encoding="utf-8")
                _git(wt, "add", ".")
                _git(wt, "commit", "-m", "beta edits alpha.txt")
                (self.paths.state / "crew" / task.id / "DONE").write_text("done\n", encoding="utf-8")
                return handle
            return super().launch(task, backend=backend, paths=paths, brief_path=brief_path, policy=policy)

    repairs: list = []
    serials: list = []

    def repair(task):  # noqa: ANN001
        repairs.append(task.id)

    def serial(task):  # noqa: ANN001
        serials.append(task.id)
        (repo / "a.txt").write_text("repaired\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "serial repair")
        return "serial"

    r = _runner(repo, paths, ConflictingLauncher(repo, paths), max_parallel=1,
                repair=repair, serial=serial)
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["a.txt"]},
        {"id": "beta", "objective": "beta", "files": ["b.txt"]},
    ])
    out = r.run(r._load_plan())
    assert repairs == ["beta"]
    assert serials == ["beta"]
    assert out[-1] == "serial"


@pytest.mark.skipif(not GIT, reason="git needed")
def test_cap_respected(repo: Path) -> None:
    paths = _paths(repo)
    launcher = FakeLauncher(repo, paths, delay=0.05)
    r = _runner(repo, paths, launcher, max_parallel=1)
    _write_plan(paths, [
        {"id": "a", "objective": "a", "files": ["a.txt"]},
        {"id": "b", "objective": "b", "files": ["b.txt"]},
        {"id": "c", "objective": "c", "files": ["c.txt"]},
    ])
    assert r.run(r._load_plan()) == ["merged", "merged", "merged"]
    assert launcher.max_active == 1


@pytest.mark.skipif(not GIT, reason="git needed")
def test_disabled_flag_is_todays_behavior(repo: Path) -> None:
    paths = _paths(repo)
    launcher = FakeLauncher(repo, paths)
    r = _runner(repo, paths, launcher, enabled=False)
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["a.txt"]},
        {"id": "beta", "objective": "beta", "files": ["b.txt"]},
    ])
    assert r.maybe_run() is None
    assert launcher.max_active == 0
    assert runner.split_check({"slices": [
        {"id": "alpha", "objective": "a", "files": ["a.txt"]},
        {"id": "beta", "objective": "b", "files": ["b.txt"]},
    ]}, repo) == "crew"


# ---- fix-round-1 findings ------------------------------------------------------------------------

@pytest.mark.skipif(not GIT, reason="git needed")
def test_glob_overlap_falls_back_single(repo: Path) -> None:
    paths = _paths(repo)
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("a\n", encoding="utf-8")
    r = _runner(repo, paths, FakeLauncher(repo, paths))
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["src/*.py"]},
        {"id": "beta", "objective": "beta", "files": ["src/a.py"]},
    ])
    assert r.maybe_run() is None
    assert not (repo / "alpha.txt").exists()


@pytest.mark.skipif(not GIT, reason="git needed")
def test_timeout_does_not_merge(repo: Path) -> None:
    paths = _paths(repo)

    class NoDone(FakeLauncher):
        def launch(self, task, *, backend, paths=None, brief_path=None, policy=None):  # noqa: ANN001
            backend.spawn(task.id, ["python", "-c", "pass"], task.worktree, {})
            return backend.handles[task.id]

    class HalfDone(FakeLauncher):
        def launch(self, task, *, backend, paths=None, brief_path=None, policy=None):  # noqa: ANN001
            if task.id != "beta":
                return backend.spawn(task.id, ["python", "-c", "pass"], task.worktree, {})
            return super().launch(task, backend=backend, paths=paths, brief_path=brief_path, policy=policy)

    r = _runner(repo, paths, HalfDone(repo, paths), timeout=0.05)
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["a.txt"]},
        {"id": "beta", "objective": "beta", "files": ["b.txt"]},
    ])
    assert r.run(r._load_plan()) == ["timeout", "merged"]
    assert not (repo / "alpha.txt").exists()
    assert (repo / "beta.txt").exists()


@pytest.mark.skipif(not GIT, reason="git needed")
def test_no_launcher_uses_headless_fallback(repo: Path) -> None:
    paths = _paths(repo)
    launched: list = []

    def headless(task):  # noqa: ANN001
        launched.append(task.title)
        (Path(task.worktree) / f"{task.id}.txt").write_text(task.id + "\n", encoding="utf-8")
        _git(Path(task.worktree), "add", ".")
        _git(Path(task.worktree), "commit", "-m", "headless")
        (paths.state / "crew" / task.id / "DONE").write_text("done\n", encoding="utf-8")

    r = runner.CrewRunner(paths, None, launcher=None, backend=FakeBackend(), headless=headless,
                          gauntlet=lambda wt: [])
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["a.txt"]},
        {"id": "beta", "objective": "beta", "files": ["b.txt"]},
    ])
    assert r.run(r._load_plan()) == ["merged", "merged"]
    assert launched == ["alpha", "beta"]


@pytest.mark.skipif(not GIT, reason="git needed")
def test_run_rechecks_overlapping_plan(repo: Path) -> None:
    paths = _paths(repo)
    launcher = FakeLauncher(repo, paths)
    r = _runner(repo, paths, launcher)
    plan = {"slices": [
        {"id": "alpha", "objective": "alpha", "files": ["same.txt"]},
        {"id": "beta", "objective": "beta", "files": ["same.txt"]},
    ]}
    assert r.run(plan) == []
    assert launcher.max_active == 0


@pytest.mark.skipif(not GIT, reason="git needed")
def test_mission_wires_gauntlet_repair_serial(repo: Path) -> None:
    from clk_harness.orchestration.mission import MissionRunner

    m = MissionRunner(_paths(repo), object(), object())
    assert m.crew.gauntlet is not None
    assert m.crew.repair is not None
    assert m.crew.serial is not None


# ---- fix-round-2 findings ------------------------------------------------------------------------

@pytest.mark.skipif(not GIT, reason="git needed")
def test_conflicted_merge_aborts_then_retries_after_repair(repo: Path) -> None:
    paths = _paths(repo)

    class ConflictingLauncher(FakeLauncher):
        def __init__(self) -> None:
            super().__init__(repo, paths)
            self.first = True

        def launch(self, task, *, backend, paths=None, brief_path=None, policy=None):  # noqa: ANN001
            wt = Path(task.worktree)
            if self.first:
                self.first = False
                (wt / "base.txt").write_text("crew\n", encoding="utf-8")
            else:
                (wt / "alpha.txt").write_text("alpha\n", encoding="utf-8")
            _git(wt, "add", ".")
            _git(wt, "commit", "-m", f"crew {task.id}")
            (self.paths.state / "crew" / task.id / "DONE").write_text("done\n", encoding="utf-8")
            return backend.spawn(task.id, ["python", "-c", "pass"], task.worktree, {})

    repaired: list = []

    def repair(task):  # noqa: ANN001
        repaired.append(task.id)

    launcher = ConflictingLauncher()
    r = _runner(repo, paths, launcher, max_parallel=1, repair=repair)
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["alpha.txt"]},
        {"id": "beta", "objective": "beta", "files": ["beta.txt"]},
    ])
    r.run(r._load_plan())
    assert repaired == ["alpha"]
    # A conflicted merge leaves MERGE_HEAD; after the abort/retry it must be gone.
    assert not (repo / ".git" / "MERGE_HEAD").exists()


@pytest.mark.skipif(not GIT, reason="git needed")
def test_headless_fallback_marks_done(repo: Path) -> None:
    paths = _paths(repo)

    class SilentAgentRunner:
        agents_cfg: dict = {}
        providers_cfg: dict = {}
        clk_cfg: dict = {}
        observer = None

        def run(self, agent_name, objective):  # noqa: ANN001
            return None

    r = runner.CrewRunner(paths, SilentAgentRunner(), launcher=None, backend=FakeBackend(),
                          headless=None, gauntlet=lambda wt: [], timeout=5.0)
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["a.txt"]},
        {"id": "beta", "objective": "beta", "files": ["b.txt"]},
    ])
    assert r.run(r._load_plan()) == ["merged", "merged"]
    assert (paths.state / "crew" / "alpha" / "DONE").exists()


@pytest.mark.skipif(not GIT, reason="git needed")
def test_split_check_rejects_declared_dependencies(repo: Path) -> None:
    paths = _paths(repo)
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    plan = {"slices": [
        {"id": "alpha", "objective": "a", "files": ["a.txt"]},
        {"id": "beta", "objective": "b", "files": ["b.txt"], "depends_on": ["alpha"]},
    ]}
    assert runner.split_check(plan, repo) == "single"


@pytest.mark.skipif(not GIT, reason="git needed")
def test_expand_files_treats_relative_and_absolute_the_same(repo: Path) -> None:
    paths = _paths(repo)
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("a\n", encoding="utf-8")
    plan = {"slices": [
        {"id": "alpha", "objective": "a", "files": ["src/*.py"]},
        {"id": "beta", "objective": "b", "files": ["src/a.py"]},
    ]}
    assert runner.split_check(plan, repo) == "single"


@pytest.mark.skipif(not GIT, reason="git needed")
def test_mission_reads_crew_config(repo: Path) -> None:
    from clk_harness.orchestration.mission import MissionRunner

    class FakeRunnerObject:
        clk_cfg = {"crew": {"enabled": False, "auto_split": False, "max_parallel": 1}}

    m = MissionRunner(_paths(repo), FakeRunnerObject(), object())
    assert m.crew.enabled is False
    assert m.crew.auto_split is False
    assert m.crew.max_parallel == 1
