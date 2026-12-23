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


def test_busy_serial_returns_running_but_callback_errors_propagate(tmp_path: Path, monkeypatch) -> None:
    from clk_harness.orchestration.crew.state import create_task, fold_status, serial_lock

    paths = Paths(tmp_path)
    task = create_task(paths, "busy", worktree=str(tmp_path))
    calls = []

    def serial(task):
        calls.append(task.id)
        raise BlockingIOError("callback failed")

    def conflict(args):
        raise runner.MergeConflict("conflict")

    crew = runner.CrewRunner(paths, serial=serial)
    progress = iter([False, True, False, True])
    monkeypatch.setattr(crew, "_merge_in_progress", lambda: next(progress))
    monkeypatch.setattr(crew, "_git", conflict)
    monkeypatch.setattr(crew, "_conflicted_files", lambda: [])
    monkeypatch.setattr(crew, "_abort_merge", lambda: True)
    before = fold_status(paths, task.id)
    with serial_lock(paths, task.id):
        assert crew._merge_local(task) == "running"
        assert not calls and fold_status(paths, task.id) == before
    with pytest.raises(BlockingIOError, match="callback failed"):
        crew._merge_local(task)
    assert calls == ["busy"]
    assert fold_status(paths, task.id)["status"] == "FAILED"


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
def test_merge_task_aborts_then_retries_after_repair(repo: Path) -> None:
    paths = _paths(repo)
    # The main line edits base.txt after the task branch's parent.
    (repo / "base.txt").write_text("main\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "main edit")
    wt = repo / "wt-conflict"
    _git(repo, "worktree", "add", "-b", "clk/conflict", str(wt), "HEAD~1")
    (wt / "base.txt").write_text("crew\n", encoding="utf-8")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "crew edit")

    from clk_harness.orchestration.crew.state import create_task

    task = create_task(paths, "conflict", title="conflict")
    task.worktree = str(wt)
    repaired: list = []

    def repair(t):  # noqa: ANN001
        repaired.append(t.id)

    r = runner.CrewRunner(paths, None, launcher=None, backend=FakeBackend(),
                          gauntlet=lambda p: [], repair=repair, serial=None)
    assert r.merge_task(task) == "failed"
    assert repaired == ["conflict"]
    # The conflicted merge was aborted, not left for the serial fallback.
    assert not (repo / ".git" / "MERGE_HEAD").exists()


@pytest.mark.skipif(not GIT, reason="git needed")
def test_headless_fallback_marks_done(repo: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from clk_harness.orchestration.agent.runner import AgentRunner

    paths = _paths(repo)

    def fake_run(self, agent_name, objective, **kwargs):  # noqa: ANN001
        (self.paths.root / f"{objective}.txt").write_text(f"{objective}\n", encoding="utf-8")
        _git(self.paths.root, "add", ".")
        _git(self.paths.root, "commit", "-m", f"headless {objective}")
        return SimpleNamespace(response=SimpleNamespace(ok=True, text="ok"))

    monkeypatch.setattr(AgentRunner, "run", fake_run)

    class SilentAgentRunner:
        agents_cfg: dict = {}
        providers_cfg: dict = {}
        clk_cfg: dict = {}
        observer = None

    r = runner.CrewRunner(paths, SilentAgentRunner(), launcher=None, backend=FakeBackend(),
                          headless=None, gauntlet=lambda wt: [], timeout=5.0)
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["a.txt"]},
        {"id": "beta", "objective": "beta", "files": ["b.txt"]},
    ])
    assert r.run(r._load_plan()) == ["merged", "merged"]
    assert (paths.state / "crew" / "alpha" / "DONE").exists()
    assert (repo / "alpha.txt").read_text(encoding="utf-8") == "alpha\n"
    assert (repo / "beta.txt").read_text(encoding="utf-8") == "beta\n"


@pytest.mark.skipif(not GIT, reason="git needed")
def test_split_check_rejects_declared_dependencies(repo: Path) -> None:
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    plan = {"slices": [
        {"id": "alpha", "objective": "a", "files": ["a.txt"]},
        {"id": "beta", "objective": "b", "files": ["b.txt"], "depends_on": ["alpha"]},
    ]}
    assert runner.split_check(plan, repo) == "single"


@pytest.mark.skipif(not GIT, reason="git needed")
def test_expand_files_treats_relative_and_absolute_the_same(repo: Path) -> None:
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("a\n", encoding="utf-8")
    plan = {"slices": [
        {"id": "alpha", "objective": "a", "files": ["src/*.py"]},
        {"id": "beta", "objective": "b", "files": ["src/a.py"]},
    ]}
    assert runner.split_check(plan, repo) == "single"


@pytest.mark.skipif(not GIT, reason="git needed")
def test_expand_files_normalizes_missing_relative_and_absolute_paths(repo: Path) -> None:
    missing = repo / "src" / "missing.py"
    assert not missing.exists()
    plan = {"slices": [
        {"id": "alpha", "objective": "a", "files": ["src/missing.py"]},
        {"id": "beta", "objective": "b", "files": [str(missing)]},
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


# ---- fix-round-3 findings ------------------------------------------------------------------------

@pytest.mark.skipif(not GIT, reason="git needed")
def test_headless_fallback_propagates_failure_and_merges_success(repo: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from clk_harness.orchestration.agent.runner import AgentRunner

    paths = _paths(repo)
    dispatched: list = []

    def fake_run(self, agent_name, objective, **kwargs):  # noqa: ANN001
        dispatched.append((self.paths.root, agent_name, objective))
        if objective == "fail-slice":
            return SimpleNamespace(response=SimpleNamespace(ok=False, text="boom"))
        (self.paths.root / "good.txt").write_text("from-headless\n", encoding="utf-8")
        _git(self.paths.root, "add", ".")
        _git(self.paths.root, "commit", "-m", "good slice")
        return SimpleNamespace(response=SimpleNamespace(ok=True, text="ok"))

    monkeypatch.setattr(AgentRunner, "run", fake_run)

    class StubBaseRunner:
        agents_cfg: dict = {}
        providers_cfg: dict = {}
        clk_cfg: dict = {}
        observer = None

    r = runner.CrewRunner(paths, StubBaseRunner(), launcher=None, backend=FakeBackend(),
                          headless=None, gauntlet=lambda wt: [], timeout=5.0)
    plan = {"slices": [
        {"id": "good", "objective": "good-slice", "files": ["good.txt"]},
        {"id": "bad", "objective": "fail-slice", "files": ["bad.txt"]},
    ]}
    assert r.run(plan) == ["merged", "failed"]
    assert len(dispatched) == 2
    assert (paths.state / "crew" / "good" / "DONE").exists()
    assert not (paths.state / "crew" / "bad" / "DONE").exists()
    assert (repo / "good.txt").read_text(encoding="utf-8") == "from-headless\n"


@pytest.mark.skipif(not GIT, reason="git needed")
def test_merge_task_leaves_preexisting_merge_untouched(repo: Path) -> None:
    from clk_harness.orchestration.crew.state import create_task

    paths = _paths(repo)
    # Create an unrelated merge already in progress in repo.
    (repo / "base.txt").write_text("main-line\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "main edit")
    _git(repo, "checkout", "-b", "other", "HEAD~1")
    (repo / "base.txt").write_text("other-line\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "other edit")
    _git(repo, "checkout", "-")
    pre = subprocess.run(["git", "merge", "--no-ff", "other"], cwd=str(repo), capture_output=True, text=True)
    assert pre.returncode != 0
    assert (repo / ".git" / "MERGE_HEAD").exists()

    wt = repo / "wt-clean"
    _git(repo, "worktree", "add", "-b", "clk/clean", str(wt), "HEAD")
    (wt / "clean.txt").write_text("clean\n", encoding="utf-8")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "clean")

    task = create_task(paths, "clean", title="clean")
    task.worktree = str(wt)
    called: list = []

    r = runner.CrewRunner(
        paths, None, launcher=None, backend=FakeBackend(),
        gauntlet=lambda p: [],
        repair=lambda t: called.append("repair"),
        serial=lambda t: called.append("serial") or "serial",
    )
    assert r.merge_task(task) == "failed"
    assert called == []
    # Pre-existing merge must still be intact.
    assert (repo / ".git" / "MERGE_HEAD").exists()


@pytest.mark.skipif(not GIT, reason="git needed")
def test_merge_task_stops_when_abort_fails(repo: Path, monkeypatch) -> None:
    from clk_harness.orchestration.crew.state import create_task

    paths = _paths(repo)
    wt = repo / "wt-abortfail"
    _git(repo, "worktree", "add", "-b", "clk/abortfail", str(wt), "HEAD")
    task = create_task(paths, "abortfail", title="abortfail")
    task.worktree = str(wt)
    called: list = []

    r = runner.CrewRunner(
        paths, None, launcher=None, backend=FakeBackend(),
        gauntlet=lambda p: [],
        repair=lambda t: called.append("repair"),
        serial=lambda t: called.append("serial") or "serial",
    )
    merge_active = {"active": False}

    def fake_git(args):  # noqa: ANN001
        if args[:2] == ["rev-parse", "-q"]:
            if merge_active["active"]:
                return "deadbeef\n"
            raise runner.MergeConflict("no merge")
        if args[:2] == ["merge", "--no-ff"]:
            merge_active["active"] = True
            raise runner.MergeConflict("CONFLICT (content): Merge conflict in base.txt")
        if args[:2] == ["diff", "--name-only"]:
            return "base.txt\n"
        if args[:2] == ["merge", "--abort"]:
            raise runner.MergeConflict("fatal: cannot abort")
        return ""

    monkeypatch.setattr(r, "_git", fake_git)
    assert r.merge_task(task) == "failed"
    assert called == []


@pytest.mark.skipif(not GIT, reason="git needed")
def test_merge_task_reruns_gauntlet_after_repair_and_merges_repaired_slice(repo: Path) -> None:
    from clk_harness.orchestration.crew.state import create_task

    paths = _paths(repo)
    main_branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(repo), capture_output=True, text=True, check=True,
    ).stdout.strip()
    (repo / "base.txt").write_text("main\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "main edit")
    wt = repo / "wt-repaired"
    _git(repo, "worktree", "add", "-b", "clk/repaired", str(wt), "HEAD~1")
    (wt / "base.txt").write_text("crew\n", encoding="utf-8")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "crew edit")

    task = create_task(paths, "repaired", title="repaired")
    task.worktree = str(wt)
    gauntlet_calls: list = []
    seen_conflicts: list = []

    def repair(t, conflict):  # noqa: ANN001
        seen_conflicts.append(conflict)
        res = subprocess.run(["git", "merge", "--no-commit", main_branch], cwd=str(wt), capture_output=True, text=True)
        if res.returncode != 0:
            (wt / "base.txt").write_text("main+crew\n", encoding="utf-8")
            _git(wt, "add", "base.txt")
        _git(wt, "commit", "-m", "merge main after repair")
        return True

    r = runner.CrewRunner(
        paths, None, launcher=None, backend=FakeBackend(),
        gauntlet=lambda p: gauntlet_calls.append(p) or [],
        repair=repair,
        serial=None,
    )
    assert r.merge_task(task) == "merged"
    assert len(gauntlet_calls) == 2
    assert seen_conflicts and "base.txt" in seen_conflicts[0]["files"]
    assert (repo / "base.txt").read_text(encoding="utf-8") == "main+crew\n"


@pytest.mark.skipif(not GIT, reason="git needed")
def test_merge_task_rejects_repair_that_fails_gauntlet(repo: Path) -> None:
    from clk_harness.orchestration.crew.state import create_task

    paths = _paths(repo)
    main_branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(repo), capture_output=True, text=True, check=True,
    ).stdout.strip()
    (repo / "base.txt").write_text("main\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "main edit")
    wt = repo / "wt-badrepair"
    _git(repo, "worktree", "add", "-b", "clk/badrepair", str(wt), "HEAD~1")
    (wt / "base.txt").write_text("crew\n", encoding="utf-8")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "crew edit")

    task = create_task(paths, "badrepair", title="badrepair")
    task.worktree = str(wt)
    gauntlet_calls = {"n": 0}

    def gauntlet(p):  # noqa: ANN001
        gauntlet_calls["n"] += 1
        return [] if gauntlet_calls["n"] == 1 else ["tests broke after repair"]

    def repair(t, conflict):  # noqa: ANN001
        res = subprocess.run(["git", "merge", "--no-commit", main_branch], cwd=str(wt), capture_output=True, text=True)
        if res.returncode != 0:
            (wt / "base.txt").write_text("broken-repair\n", encoding="utf-8")
            _git(wt, "add", "base.txt")
        _git(wt, "commit", "-m", "bad repair")
        return True

    r = runner.CrewRunner(
        paths, None, launcher=None, backend=FakeBackend(),
        gauntlet=gauntlet,
        repair=repair,
        serial=None,
    )
    assert r.merge_task(task) == "failed"
    assert gauntlet_calls["n"] == 2
    assert (repo / "base.txt").read_text(encoding="utf-8") == "main\n"


@pytest.mark.skipif(not GIT, reason="git needed")
def test_merge_task_skips_retry_when_repair_reports_failure(repo: Path) -> None:
    from types import SimpleNamespace

    from clk_harness.orchestration.crew.state import create_task

    paths = _paths(repo)
    (repo / "base.txt").write_text("main\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "main edit")
    wt = repo / "wt-repfail"
    _git(repo, "worktree", "add", "-b", "clk/repfail", str(wt), "HEAD~1")
    (wt / "base.txt").write_text("crew\n", encoding="utf-8")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "crew edit")

    task = create_task(paths, "repfail", title="repfail")
    task.worktree = str(wt)
    gauntlet_calls = {"n": 0}

    def gauntlet(p):  # noqa: ANN001
        gauntlet_calls["n"] += 1
        return []

    r = runner.CrewRunner(
        paths, None, launcher=None, backend=FakeBackend(),
        gauntlet=gauntlet,
        repair=lambda t, conflict: SimpleNamespace(response=SimpleNamespace(ok=False, text="failed")),
        serial=None,
    )
    assert r.merge_task(task) == "failed"
    assert gauntlet_calls["n"] == 1
    assert not (repo / ".git" / "MERGE_HEAD").exists()


@pytest.mark.skipif(not GIT, reason="git needed")
def test_mission_crew_repair_runs_in_slice_worktree_with_conflict_context(repo: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from clk_harness.orchestration.agent.runner import AgentRunner
    from clk_harness.orchestration.crew.state import create_task
    from clk_harness.orchestration.mission import MissionRunner

    paths = _paths(repo)
    wt = repo / "wt-mission-repair"
    _git(repo, "worktree", "add", "-b", "clk/mrep", str(wt), "HEAD")
    task = create_task(paths, "mrep", title="fix widget")
    task.worktree = str(wt)
    seen: list = []

    def fake_run(self, agent_name, objective, **kwargs):  # noqa: ANN001
        seen.append((self.paths.root, agent_name, objective))
        return SimpleNamespace(response=SimpleNamespace(ok=True, text="repaired"))

    monkeypatch.setattr(AgentRunner, "run", fake_run)

    class StubRunner:
        agents_cfg: dict = {}
        providers_cfg: dict = {}
        clk_cfg: dict = {}
        observer = None

    m = MissionRunner(paths, StubRunner(), object())
    res = m._crew_repair(task, {"files": ["base.txt"], "error": "CONFLICT in base.txt", "branch": "clk/mrep"})
    assert res.response.ok is True
    assert len(seen) == 1
    assert seen[0][0] == wt
    assert "base.txt" in seen[0][2]
    assert "CONFLICT in base.txt" in seen[0][2]


@pytest.mark.skipif(not GIT, reason="git needed")
def test_malformed_plan_falls_back_to_single(tmp_path: Path) -> None:
    # A plan whose slices are not a list of objects, or whose ids repeat or are empty, must fall
    # back to the normal workflow instead of raising AttributeError/WorktreeError mid-mission.
    assert runner.split_check({"slices": {"alpha": {"files": ["a.py"]}}}, tmp_path) == "single"
    assert runner.split_check({"slices": [{"files": ["a.py"]}]}, tmp_path) == "single"
    # A non-object element must not raise AttributeError before the list-of-objects check.
    assert runner.split_check(
        {"slices": [{"id": "x", "files": ["a.py"]}, "junk"]},
        tmp_path,
    ) == "single"
    assert runner.split_check({"slices": [None, {"id": "y"}]}, tmp_path) == "single"
    assert runner.split_check(
        {"slices": [{"id": "x", "files": ["a.py"]}, {"id": "", "files": ["b.py"]}]},
        tmp_path,
    ) == "single"
    assert runner.split_check(
        {"slices": [{"id": "x", "files": ["a.py"]}, {"id": "x", "files": ["b.py"]}]},
        tmp_path,
    ) == "single"
    assert runner.split_check(None, tmp_path) == "single"


@pytest.mark.skipif(not GIT, reason="git needed")
def test_one_launcher_failure_does_not_abort_the_run(repo: Path) -> None:
    paths = _paths(repo)
    backend = FakeBackend()
    launcher = FakeLauncher(repo, paths)
    real_launch = launcher.launch

    def launch_first_only(task, **kwargs):  # noqa: ANN001
        if task.id.endswith("beta"):
            raise RuntimeError("boom on beta")
        return real_launch(task, **kwargs)

    launcher.launch = launch_first_only  # type: ignore[method-assign]

    def always_ok(_worktree: Path) -> int:
        return 0

    crew = runner.CrewRunner(
        paths,
        None,
        launcher=launcher,
        backend=backend,
        gauntlet=lambda _worktree: [],
        repair=None,
        serial=None,
        agent_name="pi",
        timeout=5.0,
    )
    assert callable(always_ok)
    results = crew.run({
        "slices": [
            {"id": "alpha", "files": ["a.py"], "objective": "one"},
            {"id": "beta", "files": ["b.py"], "objective": "two"},
        ]
    })
    assert results == ["merged", "failed"]
    assert (repo / "alpha.txt").is_file()
    assert not (repo / "beta.txt").exists()


# ---- fix-round-6 findings ------------------------------------------------------------------------

def test_split_check_rejects_non_list_or_non_string_files(tmp_path: Path) -> None:
    assert runner.split_check(
        {"slices": [{"id": "a", "files": "ab"}, {"id": "b", "files": "cd"}]},
        tmp_path,
    ) == "single"
    assert runner.split_check(
        {"slices": [{"id": "a", "files": [123]}, {"id": "b", "files": ["b.py"]}]},
        tmp_path,
    ) == "single"
    assert runner.split_check(
        {"slices": [{"id": "a", "files": [""]}, {"id": "b", "files": ["b.py"]}]},
        tmp_path,
    ) == "single"


@pytest.mark.skipif(not GIT, reason="git needed")
def test_crew_run_cleans_merged_worktrees_and_branches_for_repeat_runs(repo: Path) -> None:
    paths = _paths(repo)
    iteration = {"n": 0}

    def headless(task):  # noqa: ANN001
        tag = f"{task.id}-run{iteration['n']}\n"
        (Path(task.worktree) / f"{task.id}.txt").write_text(tag, encoding="utf-8")
        _git(Path(task.worktree), "add", ".")
        _git(Path(task.worktree), "commit", "-m", tag.strip())

    r = runner.CrewRunner(
        paths, None, launcher=None, backend=FakeBackend(),
        headless=headless, gauntlet=lambda wt: [],
    )
    plan = {"slices": [
        {"id": "alpha", "objective": "alpha", "files": ["alpha.txt"]},
        {"id": "beta", "objective": "beta", "files": ["beta.txt"]},
    ]}

    iteration["n"] = 1
    assert r.run(plan) == ["merged", "merged"]
    assert (repo / "alpha.txt").read_text(encoding="utf-8") == "alpha-run1\n"
    assert (repo / "beta.txt").read_text(encoding="utf-8") == "beta-run1\n"
    assert not (paths.state / "crew" / "alpha" / "wt").exists()
    assert not (paths.state / "crew" / "beta" / "wt").exists()
    names = set(_git(repo, "branch", "--list").split())
    assert "clk/alpha" not in names
    assert "clk/beta" not in names
    assert any(n == "merged/clk/alpha" or n.startswith("merged/clk/alpha-") for n in names)
    assert any(n == "merged/clk/beta" or n.startswith("merged/clk/beta-") for n in names)

    iteration["n"] = 2
    assert r.run(plan) == ["merged", "merged"]
    assert (repo / "alpha.txt").read_text(encoding="utf-8") == "alpha-run2\n"
    assert (repo / "beta.txt").read_text(encoding="utf-8") == "beta-run2\n"
    assert not (paths.state / "crew" / "alpha" / "wt").exists()
    assert not (paths.state / "crew" / "beta" / "wt").exists()
    names = set(_git(repo, "branch", "--list").split())
    assert "clk/alpha" not in names
    assert "clk/beta" not in names
    assert any(n == "merged/clk/alpha" or n.startswith("merged/clk/alpha-") for n in names)
    assert any(n == "merged/clk/beta" or n.startswith("merged/clk/beta-") for n in names)


# ---- fix-round-10 findings -----------------------------------------------------------------------

@pytest.mark.skipif(not GIT, reason="git needed")
def test_reusing_occupied_id_preserves_dirty_worktree_and_unmerged_commit(repo: Path) -> None:
    from clk_harness.orchestration.crew.state import create_task, load_task
    from clk_harness.orchestration.crew.worktrees import create as create_worktree

    paths = _paths(repo)
    create_task(paths, "alpha", title="original-alpha")
    wt = create_worktree(paths, "alpha")
    (wt / "committed.txt").write_text("unmerged-commit\n", encoding="utf-8")
    _git(wt, "add", "committed.txt")
    _git(wt, "commit", "-m", "unmerged work")
    unmerged_sha = _git(wt, "rev-parse", "HEAD").strip()
    (wt / "draft.txt").write_text("precious-draft\n", encoding="utf-8")
    done_marker = paths.state / "crew" / "alpha" / "DONE"
    done_marker.write_text("prior-done\n", encoding="utf-8")

    r = runner.CrewRunner(
        paths, None, launcher=None, backend=FakeBackend(),
        headless=lambda task: False, gauntlet=lambda p: [],
    )
    plan = {"slices": [
        {"id": "alpha", "objective": "new-alpha", "files": ["a.txt"]},
        {"id": "beta", "objective": "new-beta", "files": ["b.txt"]},
    ]}
    assert r.run(plan) == ["failed", "failed"]
    assert (wt / "draft.txt").read_text(encoding="utf-8") == "precious-draft\n"
    assert _git(repo, "rev-parse", "clk/alpha").strip() == unmerged_sha
    assert load_task(paths, "alpha").title == "original-alpha"
    assert done_marker.read_text(encoding="utf-8") == "prior-done\n"


@pytest.mark.skipif(not GIT, reason="git needed")
def test_reusing_unmerged_branch_without_worktree_preserves_commit(repo: Path) -> None:
    from clk_harness.orchestration.crew.state import create_task
    from clk_harness.orchestration.crew.worktrees import create as create_worktree
    from clk_harness.orchestration.crew.worktrees import remove as remove_worktree

    paths = _paths(repo)
    create_task(paths, "alpha", title="original-alpha")
    wt = create_worktree(paths, "alpha")
    (wt / "committed.txt").write_text("unmerged-only-on-branch\n", encoding="utf-8")
    _git(wt, "add", "committed.txt")
    _git(wt, "commit", "-m", "unmerged work")
    unmerged_sha = _git(wt, "rev-parse", "HEAD").strip()
    remove_worktree(paths, "alpha")
    assert not wt.exists()

    r = runner.CrewRunner(
        paths, None, launcher=None, backend=FakeBackend(),
        headless=lambda task: False, gauntlet=lambda p: [],
    )
    plan = {"slices": [
        {"id": "alpha", "objective": "new-alpha", "files": ["a.txt"]},
        {"id": "beta", "objective": "new-beta", "files": ["b.txt"]},
    ]}
    assert r.run(plan) == ["failed", "failed"]
    assert _git(repo, "rev-parse", "clk/alpha").strip() == unmerged_sha
    assert not wt.exists()


@pytest.mark.skipif(not GIT, reason="git needed")
def test_uncommitted_slice_work_is_refused_and_preserved(repo: Path) -> None:
    paths = _paths(repo)

    def dirty_headless(task):  # noqa: ANN001
        wt = Path(task.worktree)
        (wt / f"{task.id}.txt").write_text(f"uncommitted-{task.id}\n", encoding="utf-8")
        if task.id == "beta":
            _git(wt, "add", f"{task.id}.txt")
        return True

    r = runner.CrewRunner(
        paths, None, launcher=None, backend=FakeBackend(),
        headless=dirty_headless, gauntlet=lambda wt: [],
    )
    plan = {"slices": [
        {"id": "alpha", "objective": "alpha", "files": ["alpha.txt"]},
        {"id": "beta", "objective": "beta", "files": ["beta.txt"]},
    ]}
    assert r.run(plan) == ["failed", "failed"]
    assert (paths.state / "crew" / "alpha" / "wt" / "alpha.txt").read_text(encoding="utf-8") == "uncommitted-alpha\n"
    assert (paths.state / "crew" / "beta" / "wt" / "beta.txt").read_text(encoding="utf-8") == "uncommitted-beta\n"


@pytest.mark.skipif(not GIT, reason="git needed")
def test_uncommitted_repair_work_is_refused_and_preserved(repo: Path) -> None:
    from clk_harness.orchestration.crew.state import create_task

    paths = _paths(repo)
    (repo / "base.txt").write_text("main\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "main edit")
    wt = repo / "wt-dirtyrepair"
    _git(repo, "worktree", "add", "-b", "clk/dirtyrepair", str(wt), "HEAD~1")
    (wt / "base.txt").write_text("crew\n", encoding="utf-8")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "crew edit")

    task = create_task(paths, "dirtyrepair", title="dirtyrepair")
    task.worktree = str(wt)
    retry_attempts = {"n": 0}
    orig_git = None

    def dirty_repair(t, conflict):  # noqa: ANN001
        (wt / "repair-draft.txt").write_text("uncommitted-repair\n", encoding="utf-8")
        return True

    r = runner.CrewRunner(
        paths, None, launcher=None, backend=FakeBackend(),
        gauntlet=lambda p: [], repair=dirty_repair, serial=None,
    )
    orig_git = r._git

    def counting_git(args):  # noqa: ANN001
        if args[:2] == ["merge", "--no-ff"]:
            retry_attempts["n"] += 1
        return orig_git(args)

    r._git = counting_git  # type: ignore[method-assign]
    assert r.merge_task(task) == "failed"
    assert retry_attempts["n"] == 1
    assert (wt / "repair-draft.txt").read_text(encoding="utf-8") == "uncommitted-repair\n"


# ---- fix-round-11 findings -----------------------------------------------------------------------

@pytest.mark.skipif(not GIT, reason="git needed")
def test_parallel_headless_slices_preserve_distinct_transcripts_at_same_second(
    repo: Path, monkeypatch,
) -> None:
    from clk_harness.orchestration.agent.runner import AgentRunner
    from clk_harness.orchestration.agent.transcript import AgentRun
    from clk_harness.providers.base import AgentResponse

    paths = _paths(repo)
    fixed_ts = "2026-12-15T03:00:00"

    def fake_run(self, agent_name, objective, **kwargs):  # noqa: ANN001
        (self.paths.root / f"{objective}.txt").write_text(f"{objective}\n", encoding="utf-8")
        _git(self.paths.root, "add", ".")
        _git(self.paths.root, "commit", "-m", f"slice {objective}")
        resp = AgentResponse(ok=True, text=f"response-for-{objective}")
        arun = AgentRun(
            agent=agent_name,
            objective=objective,
            response=resp,
            started_at=fixed_ts,
            finished_at=fixed_ts,
        )
        self._record(arun, f"prompt-for-{objective}", "fake-provider")
        return arun

    monkeypatch.setattr(AgentRunner, "run", fake_run)

    class StubBaseRunner:
        agents_cfg: dict = {}
        providers_cfg: dict = {}
        clk_cfg: dict = {}
        observer = None

    r = runner.CrewRunner(
        paths, StubBaseRunner(), launcher=None, backend=FakeBackend(),
        headless=None, gauntlet=lambda wt: [], max_parallel=2, timeout=5.0,
    )
    plan = {"slices": [
        {"id": "alpha", "objective": "alpha", "files": ["alpha.txt"]},
        {"id": "beta", "objective": "beta", "files": ["beta.txt"]},
    ]}
    assert r.run(plan) == ["merged", "merged"]

    mem_lines = [
        json.loads(line)
        for line in (paths.state / "agent_memory.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(mem_lines) == 2
    run_ids = [entry["run_id"] for entry in mem_lines]
    assert len(set(run_ids)) == 2

    by_obj = {entry["objective"]: entry["run_id"] for entry in mem_lines}
    for obj in ("alpha", "beta"):
        run_dir = paths.runs / by_obj[obj]
        assert (run_dir / "prompt.txt").read_text(encoding="utf-8") == f"prompt-for-{obj}"
        assert (run_dir / "response.txt").read_text(encoding="utf-8") == f"response-for-{obj}"
        meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
        assert meta["run_id"] == by_obj[obj]
        assert meta["objective"] == obj


@pytest.mark.skipif(not GIT, reason="git needed")
def test_runner_records_the_project_yolo_policy_on_the_task(repo: Path, monkeypatch) -> None:
    from clk_harness.orchestration.crew import prmode

    paths = _paths(repo)
    launcher = FakeLauncher(repo, paths)
    r = _runner(repo, paths, launcher, clk_cfg={"crew": {"ship_mode": "direct-pr", "yolo": True}})
    monkeypatch.setattr(
        runner, "open_pr",
        lambda *a, **k: prmode.PrResult(ok=False, degraded=True, reason="no remote"),
    )
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["a.txt"]},
        {"id": "beta", "objective": "beta", "files": ["b.txt"]},
    ])

    assert r.maybe_run() == ["merged", "merged"]
    meta = json.loads(
        (paths.state / "crew" / "alpha" / "meta.json").read_text(encoding="utf-8")
    )
    assert meta["pr_yolo"] is True


@pytest.mark.skipif(not GIT, reason="git needed")
def test_degraded_pr_logs_that_the_local_merge_ran(repo: Path, monkeypatch) -> None:
    from clk_harness.orchestration.crew import prmode

    paths = _paths(repo)
    launcher = FakeLauncher(repo, paths)
    r = _runner(repo, paths, launcher, clk_cfg={"crew": {"ship_mode": "direct-pr"}})
    monkeypatch.setattr(
        runner, "open_pr",
        lambda *a, **k: prmode.PrResult(ok=False, degraded=True, reason="no remote"),
    )
    _write_plan(paths, [
        {"id": "alpha", "objective": "alpha", "files": ["a.txt"]},
        {"id": "beta", "objective": "beta", "files": ["b.txt"]},
    ])

    assert r.maybe_run() == ["merged", "merged"]
    log = (paths.state / "crew" / "alpha" / "status.log").read_text(encoding="utf-8")
    assert "PR_DEGRADED" in log
    assert "PR_SKIPPED" in log
    assert "local merge ran" in log
