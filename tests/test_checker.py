"""Slice 4: a separate checker writes a test (clk-omega-ideas)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from clk_harness.config import Paths
from clk_harness.orchestration import checker, sandbox


def _paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


class _FakeRunner:
    def __init__(self, text: str, ok: bool = True) -> None:
        self.text = text
        self.ok = ok
        self.prompts: list = []

    def run(self, agent, objective, **kwargs):
        self.prompts.append((agent, objective))
        return SimpleNamespace(response=SimpleNamespace(text=self.text, ok=self.ok), files_written=[])


class _DenyPolicy:
    def check(self, *, action, target):
        from clk_harness.policy import Verdict

        return Verdict(allowed=False, ask=True, reason="denied by the test")


def _script(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "check.py"
    p.write_text(body, encoding="utf-8")
    return p


# --- prompt and script extraction -----------------------------------------


def test_the_prompt_holds_the_requirement_and_the_result_location() -> None:
    prompt = checker.build_prompt("Req: count faster", "/tmp/wt")
    assert "Req: count faster" in prompt
    assert "/tmp/wt" in prompt


def test_a_fenced_block_is_extracted() -> None:
    assert checker.extract_script("here:\n```python\nprint('PASS')\n```\n") == "print('PASS')"


def test_plain_text_is_not_a_script() -> None:
    assert checker.extract_script("print('PASS')") is None
    assert checker.extract_script("") is None


# --- verdict parsing -------------------------------------------------------


@pytest.mark.parametrize(
    "output,rc,expected",
    [
        ("PASS\n", 0, "pass"),
        ("some log\nPASS\n", 0, "pass"),
        ("PASS\n", 1, None),
        ("FAIL\n", 0, "fail"),
        ("FAIL\n", 1, "fail"),
        ("PASS\nFAIL: login\n", 1, None),
        ("PASS\nFAIL\n", 1, "fail"),
        ("no verdict here\n", 0, None),
        ("", 0, None),
        ("PASS to the limit\n", 0, None),
        ("0 failed\n", 0, None),
    ],
)
def test_parse_output(output: str, rc: int, expected) -> None:
    assert checker.parse_output(output, rc) == expected


# --- the sandboxed runner --------------------------------------------------


def test_no_policy_is_insufficient(tmp_path: Path) -> None:
    script = _script(tmp_path, "print('PASS')\n")
    r = sandbox.run_sandboxed(script, tmp_path, policy=None)
    assert r.insufficient and r.returncode is None


def test_a_missing_script_is_insufficient(tmp_path: Path) -> None:
    from clk_harness.policy import Policy

    r = sandbox.run_sandboxed(tmp_path / "nope.py", tmp_path, policy=Policy(paths=_paths(tmp_path)))
    assert r.insufficient


def test_a_denied_command_is_insufficient(tmp_path: Path) -> None:
    script = _script(tmp_path, "print('PASS')\n")
    r = sandbox.run_sandboxed(script, tmp_path, policy=_DenyPolicy())
    assert r.insufficient and "denied" in r.reason


def test_the_script_runs_in_the_worktree_not_main(tmp_path: Path) -> None:
    from clk_harness.policy import Policy

    main = tmp_path / "main"
    main.mkdir()
    worktree = tmp_path / "wt"
    worktree.mkdir()
    script = _script(
        tmp_path,
        "from pathlib import Path\nPath('marker.txt').write_text('hi')\nprint('PASS')\n",
    )
    r = sandbox.run_sandboxed(
        script, worktree, policy=Policy(paths=Paths(root=worktree)),
    )
    assert not r.insufficient
    assert (worktree / "marker.txt").read_text(encoding="utf-8") == "hi"
    assert not (main / "marker.txt").exists()


def test_a_timeout_is_insufficient(tmp_path: Path) -> None:
    from clk_harness.policy import Policy

    script = _script(tmp_path, "import time\ntime.sleep(5)\nprint('PASS')\n")
    r = sandbox.run_sandboxed(script, tmp_path, timeout=1, policy=Policy(paths=_paths(tmp_path)))
    assert r.insufficient and r.reason == "timeout"


# --- run_checker -----------------------------------------------------------


def test_no_worktree_is_insufficient(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    result = checker.run_checker(
        paths, None, "req", "001", runner=_FakeRunner("```python\nprint('PASS')\n```"),
    )
    assert result.verdict is None and result.reason


def test_no_script_is_insufficient(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    result = checker.run_checker(
        paths, worktree, "req", "001", runner=_FakeRunner("I cannot help with that."),
    )
    assert result.verdict is None and "no script" in result.reason


def test_a_passing_checker_saves_the_script(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    runner = _FakeRunner("```python\nprint('PASS')\n```")
    result = checker.run_checker(paths, worktree, "req", "001", runner=runner)
    assert result.verdict == "pass"
    assert result.script_path and Path(result.script_path).is_file()
    assert runner.prompts[0][0] == "checker"
    assert "req" in runner.prompts[0][1]


def test_a_failing_checker_returns_fail(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    result = checker.run_checker(
        paths, worktree, "req", "001", runner=_FakeRunner("```python\nprint('FAIL')\n```"),
    )
    assert result.verdict == "fail"


def test_a_crashing_checker_is_insufficient(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    result = checker.run_checker(
        paths, worktree, "req", "001",
        runner=_FakeRunner("```python\nimport sys\nsys.exit(1)\n```"),
    )
    assert result.verdict is None and result.reason == "no verdict"
