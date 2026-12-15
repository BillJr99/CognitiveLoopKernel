"""`clk run --workflow NAME` validates the name before it drives anything.

Cheap review of a98c23a (omp-tmp3 High): the guard that rejects an unknown
workflow name had no test of its own on the fast offline suite, so a
regression that moved the check below the `--once` branch would stay green.
These drive `cmd_run` in-process against a hand-made `.clk/` layout (no
`clk init`, so no venv and no provider), with the mission and the workflow
runner stubbed out.
"""

import argparse
from pathlib import Path
from types import SimpleNamespace

import pytest

from clk_harness import cli as cli_mod


def _project(tmp_path: Path, workflows: tuple[str, ...] = ("engineering",)) -> Path:
    config = tmp_path / ".clk" / "config"
    (config / "workflows").mkdir(parents=True)
    (config / "clk.config.json").write_text("{}\n", encoding="utf-8")
    for name in workflows:
        (config / "workflows" / f"{name}.yaml").write_text("stages: []\n", encoding="utf-8")
    return tmp_path


def _args(**over: object) -> argparse.Namespace:
    base: dict[str, object] = {
        "once": False,
        "workflow": None,
        "resume": False,
        "dry_run": False,
    }
    base.update(over)
    return argparse.Namespace(**base)


def test_unknown_workflow_name_is_rejected_before_the_mission(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    root = _project(tmp_path)
    monkeypatch.chdir(root)
    driven: list[str] = []
    monkeypatch.setattr(
        cli_mod, "_drive_mission", lambda *a, **k: driven.append("mission") or 0
    )

    rc = cli_mod.cmd_run(_args(workflow="nope"))

    assert rc == 2
    assert driven == [], "an unknown workflow must not reach the mission runner"
    err = capsys.readouterr().err
    assert "workflow not found" in err
    # The message names the project-relative path, not an absolute temp path.
    assert "config/workflows/nope.yaml" in err
    assert str(root) not in err


def test_unknown_workflow_name_is_rejected_on_the_once_path_too(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    root = _project(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setattr(cli_mod, "init_log_file", lambda *a, **k: None)
    monkeypatch.setattr(cli_mod, "_make_runner", lambda paths: object())
    monkeypatch.setattr(cli_mod, "WorkflowRunner", lambda paths, runner: object())

    rc = cli_mod.cmd_run(_args(once=True, workflow="nope"))

    assert rc == 2
    assert "workflow not found" in capsys.readouterr().err


def test_known_workflow_name_still_reaches_the_runner(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    root = _project(tmp_path)
    monkeypatch.chdir(root)
    seen: dict[str, object] = {}

    class _FakeWorkflowRunner:
        def __init__(self, paths, runner) -> None:
            seen["paths"] = paths

        def run(self, wf, dry_run: bool = False):
            seen["workflow"] = wf
            seen["dry_run"] = dry_run
            return []

    monkeypatch.setattr(cli_mod, "WorkflowRunner", _FakeWorkflowRunner)
    monkeypatch.setattr(cli_mod, "_make_runner", lambda paths: object())
    monkeypatch.setattr(cli_mod, "load_workflow", lambda path: f"wf:{Path(path).name}")

    rc = cli_mod.cmd_run(_args(once=True, workflow="engineering", dry_run=True))

    assert rc == 0, capsys.readouterr().err
    assert seen["workflow"] == "wf:engineering.yaml"
    assert seen["dry_run"] is True


@pytest.mark.parametrize("dry_run", [False, True])
def test_named_workflow_selects_the_mission_phase(tmp_path, monkeypatch, dry_run):
    monkeypatch.chdir(_project(tmp_path, ("custom",)))
    runner = SimpleNamespace(clk_cfg={"mission": {"charter_first": False}})
    monkeypatch.setattr(cli_mod, "_make_runner", lambda paths: runner)
    monkeypatch.setattr(cli_mod, "_make_evaluator", lambda paths: object())
    monkeypatch.setattr(cli_mod.MissionRunner, "_idea_objective", lambda self: "build")
    phases = []

    def inspect_plan(self, plan):
        phases.extend((phase.engine, phase.workflow) for phase in plan.phases)
        return True  # Stop before dispatching a provider.

    monkeypatch.setattr(cli_mod.MissionRunner, "_mission_complete", inspect_plan)
    cli_mod.cmd_run(_args(workflow="custom", dry_run=dry_run))

    assert phases == [("workflow", "custom")]


def test_named_workflow_cannot_silently_replace_a_resumed_plan(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(_project(tmp_path, ("custom",)))
    monkeypatch.setattr(cli_mod, "_drive_mission", lambda *a, **k: pytest.fail("drove mission"))

    assert cli_mod.cmd_run(_args(workflow="custom", resume=True)) == 2
    assert "--workflow" in capsys.readouterr().err


def test_named_workflow_cannot_select_a_file_outside_workflows(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(_project(tmp_path))
    (tmp_path / ".clk/config/other.yaml").write_text("stages: []\n", encoding="utf-8")
    monkeypatch.setattr(cli_mod, "_drive_mission", lambda *a, **k: pytest.fail("drove mission"))

    assert cli_mod.cmd_run(_args(workflow="../other")) == 2
    assert "workflow not found" in capsys.readouterr().err
