"""Exercise the prompt CLI without a provider account or user configuration."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("flags", [("--headless", "--json"), ("--json", "--headless")])
def test_headless_json_lines_parse(tmp_path: Path, flags: tuple[str, str]) -> None:
    # Exercise both a new name and the suffix used when a project already exists.
    if flags[0] == "--json":
        (tmp_path / "demo").mkdir()
    expected = "demo-2" if (tmp_path / "demo").exists() else "demo"
    result = subprocess.run(
        [sys.executable, "-m", "clk_harness.cli", *flags, "--name", "demo", "build a budget app"],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "HOME": str(tmp_path),
            "CLK_DISABLE_API": "1",
            "CLK_PROVIDER": "shell",
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        input="",
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / expected / "PROMPT.md").is_file()
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert events == [{"event": "project_created", "project": expected}]


def test_readme_quick_start_does_not_use_prompt_as_a_goal() -> None:
    """`prompt` is a real subcommand now, so it cannot be the example goal."""
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    assert 'clk "prompt"' not in readme
    assert 'clk --headless "prompt"' not in readme
    assert '--name demo "prompt"' not in readme
