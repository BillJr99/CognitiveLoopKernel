"""Slice 4: a separate checker writes a test (clk-omega-ideas)."""

from __future__ import annotations

import os
import subprocess
import sys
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


def _fake_container_runner(cmd, timeout=None):
    """A stand-in for docker: run the staged script in the worktree.

    It applies the same short allow-list environment as the real container
    command, so the environment tests hold without a daemon.
    """
    mounts = {}
    for i, part in enumerate(cmd):
        if part == "--mount":
            spec = cmd[i + 1]
            src = spec.split("source=", 1)[1].split(",", 1)[0]
            tgt = spec.split("target=", 1)[1].split(",", 1)[0]
            mounts[tgt] = src
    name = cmd[-1].split("/")[-1]
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": mounts["/scratch"],
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }
    return subprocess.run(
        [sys.executable, str(Path(mounts["/scratch"]) / name)],
        cwd=mounts["/work"], capture_output=True, text=True, timeout=timeout, env=env,
    )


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

    r = sandbox.run_sandboxed(
        tmp_path / "nope.py", tmp_path,
        policy=Policy(paths=_paths(tmp_path)), docker_available_fn=lambda: True,
    )
    assert r.insufficient


def test_a_denied_command_is_insufficient(tmp_path: Path) -> None:
    script = _script(tmp_path, "print('PASS')\n")
    r = sandbox.run_sandboxed(
        script, tmp_path, policy=_DenyPolicy(), docker_available_fn=lambda: True,
    )
    assert r.insufficient and "denied" in r.reason


def test_no_container_tool_is_insufficient_and_the_script_does_not_run(tmp_path: Path) -> None:
    from clk_harness.policy import Policy

    worktree = tmp_path / "wt"
    worktree.mkdir()
    script = _script(
        tmp_path,
        "from pathlib import Path\nPath('ran.txt').write_text('x')\nprint('PASS')\n",
    )
    r = sandbox.run_sandboxed(
        script, worktree, policy=Policy(paths=Paths(root=worktree)),
        docker_available_fn=lambda: False,
    )
    assert r.insufficient and r.reason == "no sandbox"
    assert not (worktree / "ran.txt").exists()


def test_the_container_command_is_confined(tmp_path: Path) -> None:
    cmd = sandbox._checker_container_command(
        tmp_path / "wt", "check.py", tmp_path / "scratch", "clk", "clk-checker-x",
    )
    joined = " ".join(cmd)
    assert "--network none" in joined
    assert "--read-only" in joined
    assert "target=/work,readonly" in joined
    envs = [cmd[i + 1] for i, part in enumerate(cmd[:-1]) if part == "--env"]
    assert envs
    assert all(e.startswith(("PATH=", "HOME=/scratch", "LANG=")) for e in envs)


def test_the_script_does_not_see_the_parent_environment(tmp_path, monkeypatch) -> None:
    from clk_harness.policy import Policy

    monkeypatch.setenv("CLK_CHECKER_SECRET", "parent-value")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    script = _script(
        tmp_path,
        "import os\nprint('secret=' + os.environ.get('CLK_CHECKER_SECRET', 'absent'))\n",
    )
    r = sandbox.run_sandboxed(
        script, worktree, policy=Policy(paths=Paths(root=worktree)),
        docker_available_fn=lambda: True, container_runner=_fake_container_runner,
    )
    assert not r.insufficient
    assert "secret=absent" in r.output


def test_stderr_does_not_become_the_verdict(tmp_path: Path) -> None:
    from clk_harness.policy import Policy

    worktree = tmp_path / "wt"
    worktree.mkdir()
    script = _script(
        tmp_path,
        "import sys\nsys.stderr.write('warning\\n')\nprint('PASS')\n",
    )
    r = sandbox.run_sandboxed(
        script, worktree, policy=Policy(paths=Paths(root=worktree)),
        docker_available_fn=lambda: True, container_runner=_fake_container_runner,
    )
    assert not r.insufficient
    assert r.output.strip() == "PASS"


def test_a_timeout_is_insufficient(tmp_path: Path) -> None:
    from clk_harness.policy import Policy

    script = _script(tmp_path, "import time\ntime.sleep(5)\nprint('PASS')\n")
    r = sandbox.run_sandboxed(
        script, tmp_path, policy=Policy(paths=_paths(tmp_path)), timeout=1,
        docker_available_fn=lambda: True, container_runner=_fake_container_runner,
    )
    assert r.insufficient and r.reason == "timeout"


# --- run_checker -----------------------------------------------------------


def test_a_timeout_stops_the_container_not_only_the_docker_client(tmp_path: Path) -> None:
    from clk_harness.policy import Policy

    script = tmp_path / "loop.py"
    script.write_text("while True: pass", encoding="utf-8")
    calls = []

    def runner(cmd, timeout=None):
        calls.append([str(part) for part in cmd])
        if cmd[1] == "run":
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    r = sandbox.run_sandboxed(
        script, tmp_path, policy=Policy(paths=_paths(tmp_path)), timeout=1,
        docker_available_fn=lambda: True, container_runner=runner,
    )
    assert r.insufficient and r.reason == "timeout"
    name = calls[0][calls[0].index("--name") + 1]
    assert calls[1:] == [["docker", "kill", name]]


def test_no_worktree_is_insufficient(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    result = checker.run_checker(
        paths, None, "req", "001",
        runner=_FakeRunner("```python\nprint('PASS')\n```"),
        docker_available_fn=lambda: True,
    )
    assert result.verdict is None and result.reason


def test_no_script_is_insufficient(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    result = checker.run_checker(
        paths, worktree, "req", "001",
        runner=_FakeRunner("I cannot help with that."),
        docker_available_fn=lambda: True, container_runner=_fake_container_runner,
    )
    assert result.verdict is None and "no script" in result.reason


def test_a_passing_checker_saves_the_script(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    runner = _FakeRunner("```python\nprint('PASS')\n```")
    result = checker.run_checker(
        paths, worktree, "req", "001", runner=runner,
        docker_available_fn=lambda: True, container_runner=_fake_container_runner,
    )
    assert result.verdict == "pass"
    assert result.script_path and Path(result.script_path).is_file()
    assert runner.prompts[0][0] == "checker"
    assert "req" in runner.prompts[0][1]


def test_a_failing_checker_returns_fail(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    result = checker.run_checker(
        paths, worktree, "req", "001",
        runner=_FakeRunner("```python\nprint('FAIL')\n```"),
        docker_available_fn=lambda: True, container_runner=_fake_container_runner,
    )
    assert result.verdict == "fail"


def test_a_crashing_checker_is_insufficient(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    result = checker.run_checker(
        paths, worktree, "req", "001",
        runner=_FakeRunner("```python\nimport sys\nsys.exit(1)\n```"),
        docker_available_fn=lambda: True, container_runner=_fake_container_runner,
    )
    assert result.verdict is None and result.reason == "no verdict"


# --- the real container ----------------------------------------------------


def _clk_image(tmp_path: Path) -> str:
    import shutil

    if shutil.which("docker") is None:
        pytest.skip("docker not available")
    image = f"clk-checker-test-{os.getpid()}"
    build = subprocess.run(
        ["docker", "build", "-t", image, str(Path(__file__).resolve().parents[1])],
        capture_output=True, text=True, check=False,
    )
    if build.returncode != 0:
        pytest.skip("image build failed")
    return image


@pytest.mark.docker
def test_a_script_cannot_write_outside_the_worktree_in_a_container(tmp_path) -> None:
    image = _clk_image(tmp_path)
    from clk_harness.policy import Policy

    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "app.txt").write_text("base\n", encoding="utf-8")
    script = _script(
        tmp_path,
        "from pathlib import Path\n"
        "try:\n"
        "    Path('/tmp/clk_checker_evil').write_text('x')\n"
        "    print('FAIL')\n"
        "except Exception:\n"
        "    print('PASS')\n",
    )
    r = sandbox.run_sandboxed(
        script, worktree, policy=Policy(paths=Paths(root=worktree)),
        docker_available_fn=lambda: True, image=image,
    )
    assert not r.insufficient
    assert r.output.strip() == "PASS"


@pytest.mark.docker
def test_the_script_cannot_read_the_parent_environment_through_proc(tmp_path, monkeypatch) -> None:
    image = _clk_image(tmp_path)
    from clk_harness.policy import Policy

    marker = "CLK_CHECKER_MARKER_XYZ"
    monkeypatch.setenv(marker, "made-up-value")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    script = _script(
        tmp_path,
        "import glob\n"
        f"marker = '{marker}'\n"
        "found = False\n"
        "for path in glob.glob('/proc/*/environ'):\n"
        "    try:\n"
        "        data = open(path, 'rb').read().decode('utf-8', 'replace')\n"
        "    except Exception:\n"
        "        continue\n"
        "    if marker in data:\n"
        "        found = True\n"
        "print('FAIL' if found else 'PASS')\n",
    )
    r = sandbox.run_sandboxed(
        script, worktree, policy=Policy(paths=Paths(root=worktree)),
        docker_available_fn=lambda: True, image=image,
    )
    assert not r.insufficient
    assert r.output.strip() == "PASS"
