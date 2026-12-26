"""Validation runner.

Runs a list of shell commands and returns a structured result. Used by
the loops to gate "did this iteration improve the system?".
"""

from __future__ import annotations

import glob
import json
import os
import shlex
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..utils.logging_utils import log_exception

# A junit xml larger than this is project output, not a report to trust.
JUNIT_MAX_BYTES = 20 * 1024 * 1024

# A command with any of these is not one simple command: a pipeline, a
# sequence, a redirect or a substitution. ``--junitxml`` is only appended to a
# simple command, so it can never land on the wrong program (round 2 H1).
_SHELL_METACHARS = ";&|><\n$`#"

_SEVERITY = {"passed": 0, "skipped": 1, "failed": 2}


@dataclass
class CheckResult:
    command: str
    ok: bool
    rc: int
    output: str


@dataclass
class EvalResult:
    ok: bool
    checks: List[CheckResult] = field(default_factory=list)
    # True when the only gate available was a weak smoke (e.g. compileall)
    # because no real test command could be derived. The done-gate uses this
    # to adaptively relax its tests-green requirement for projects that have
    # no meaningful test suite (docs / research / content).
    weak: bool = False
    # Test id -> passed, failed or skipped. Empty when the command gave no
    # per-test results at all (a non-pytest command still names its own id).
    tests: Dict[str, str] = field(default_factory=dict)

    def summary(self) -> str:
        rows = []
        for c in self.checks:
            mark = "PASS" if c.ok else "FAIL"
            rows.append(f"{mark} rc={c.rc} :: {c.command}")
        out = "\n".join(rows) or "(no checks)"
        if self.weak:
            out += "\n(weak gate: no real test command derived)"
        return out


def regressions(before: EvalResult, after: EvalResult) -> List[str]:
    """Test ids that passed before and now failed, were skipped, or are missing.

    Only the per-test results decide; nothing else (score, weak, command text)
    is consulted yet.
    """
    out: List[str] = []
    for tid, status in before.tests.items():
        if status == "passed" and after.tests.get(tid) != "passed":
            out.append(tid)
    return sorted(out)


def _is_pytest(cmd: str) -> bool:
    """Whether [cmd] runs pytest, with or without arguments."""
    try:
        parts = shlex.split(cmd)
    except Exception:
        return False
    for i, part in enumerate(parts):
        if part == "pytest" or part.endswith("/pytest"):
            return True
        if part in ("-m", "--module") and i + 1 < len(parts) and parts[i + 1] == "pytest":
            return True
    return False


def _is_simple_command(cmd: str) -> bool:
    """Whether [cmd] is one simple command, with no shell metacharacters."""
    return not any(c in cmd for c in _SHELL_METACHARS)


def _junit_arg(cmd: str) -> Optional[str]:
    """The junit xml path already named in [cmd], or None."""
    try:
        parts = shlex.split(cmd)
    except Exception:
        return None
    for i, part in enumerate(parts):
        for flag in ("--junitxml=", "--junit-xml="):
            if part.startswith(flag):
                return part.split("=", 1)[1]
        if part in ("--junitxml", "--junit-xml") and i + 1 < len(parts):
            return parts[i + 1]
    return None


def _parse_junit(path: Optional[str]) -> Dict[str, str]:
    """Test ids and results from a junit xml; {} when it is absent or not trustworthy.

    The xml is project output: a DOCTYPE is refused (no entity expansion), a
    size cap bounds the read, and a missing, broken or half-written file gives
    an empty result, never an error and never a pass.
    """
    if not path:
        return {}
    try:
        if not os.path.isfile(path):
            return {}
        size = os.path.getsize(path)
        if size == 0 or size > JUNIT_MAX_BYTES:
            return {}
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except Exception:
        return {}
    if "<!doctype" in text.lower():
        return {}
    try:
        root = ET.fromstring(text)
    except Exception:
        return {}
    out: Dict[str, str] = {}
    for case in root.iter("testcase"):
        classname = case.get("classname") or ""
        name = case.get("name") or ""
        tid = f"{classname}::{name}" if classname else name
        if not tid:
            continue
        status = "passed"
        for child in case:
            tag = child.tag if isinstance(child.tag, str) else ""
            tag = tag.lower()
            if tag in ("failure", "error"):
                status = "failed"
                break
            if tag == "skipped":
                status = "skipped"
        # failed beats skipped beats passed, and one id seen twice keeps the
        # worst of its sightings (round 2 M1).
        if tid not in out or _SEVERITY[status] > _SEVERITY[out[tid]]:
            out[tid] = status
    return out


def _written_this_run(path: str, before: Optional[tuple]) -> bool:
    """Whether [path] changed during this run; an unchanged file is an old report."""
    if before is None:
        return True
    try:
        st = Path(path).stat()
    except OSError:
        return False
    return (st.st_mtime_ns, st.st_size) != before


def derive_validation(root: Path) -> Tuple[List[str], bool]:
    """Best-effort default validation command(s) inferred from project shape.

    Returns ``(commands, weak)``. ``weak`` is True when the only thing we
    could find is a smoke check (no real test suite), so callers can surface
    ``eval=weak`` and the done-gate can adaptively relax tests-green.

    Detection order: pytest (tests/ or test_*.py) -> npm test (package.json
    with a real test script) -> pytest fallback (pyproject/setup) -> python
    compileall smoke -> always-pass weak sentinel.
    """
    root = Path(root)
    try:
        has_tests_dir = (root / "tests").is_dir()
        py_test_files = bool(
            glob.glob(str(root / "**" / "test_*.py"), recursive=True)
            or glob.glob(str(root / "**" / "*_test.py"), recursive=True)
        )
        if has_tests_dir or py_test_files:
            return (["python -m pytest -q"], False)

        pkg = root / "package.json"
        if pkg.is_file():
            try:
                data = json.loads(pkg.read_text(encoding="utf-8"))
                test_script = ((data.get("scripts") or {}).get("test") or "").strip()
                if test_script and "no test specified" not in test_script:
                    return (["npm test --silent"], False)
            except Exception as exc:
                log_exception("orchestration.evaluator.derive_validation.pkg", exc)

        if (root / "pyproject.toml").is_file() or (root / "setup.py").is_file():
            return (["python -m pytest -q"], False)

        # No real test command — fall back to a weak smoke gate.
        if glob.glob(str(root / "**" / "*.py"), recursive=True):
            return (["python -m compileall -q ."], True)
    except Exception as exc:
        log_exception("orchestration.evaluator.derive_validation", exc)

    # Nothing better: an always-pass sentinel, explicitly weak so callers and
    # the done-gate know this was not a real evaluation.
    return (["test -d ."], True)


class Evaluator:
    """Run a list of shell commands as validation gates."""

    def __init__(
        self,
        root: Path,
        default_checks: Optional[List[str]] = None,
        timeout: int = 180,
        *,
        auto_derive: bool = False,
        derived_command: Optional[str] = None,
    ) -> None:
        self.root = root
        self.default_checks = list(default_checks or [])
        self.timeout = timeout
        self.auto_derive = auto_derive
        self.derived_command = derived_command

    def run(self, checks: Optional[List[str]] = None) -> EvalResult:
        cmds = list(checks if checks is not None else self.default_checks)
        weak = False
        # FM4: never vacuously pass. When no explicit checks were configured,
        # derive a real validation command from the project shape instead of
        # treating "no checks" as success.
        if not cmds and self.auto_derive:
            if self.derived_command:
                cmds = [self.derived_command]
            else:
                cmds, weak = derive_validation(self.root)
        if not cmds:
            # No evaluation available and auto-derive disabled: report a
            # failed (not silently-passing) gate so the loop keeps working.
            return EvalResult(ok=False, checks=[], weak=True)
        results: List[CheckResult] = []
        tests: Dict[str, str] = {}
        all_ok = True
        for cmd in cmds:
            run_cmd = cmd
            tmp_junit: Optional[str] = None
            junit: Optional[str] = None
            before: Optional[tuple] = None
            pytest = _is_pytest(cmd)
            simple = _is_simple_command(cmd)
            if pytest and simple:
                named = _junit_arg(cmd)
                if named is not None:
                    p = Path(named)
                    if not p.is_absolute():
                        p = Path(self.root) / p
                    junit = str(p)
                    try:
                        st = p.stat()
                        before = (st.st_mtime_ns, st.st_size)
                    except OSError:
                        before = None
                else:
                    fd, tmp_junit = tempfile.mkstemp(prefix="clk-junit-", suffix=".xml")
                    os.close(fd)
                    junit = tmp_junit
                    run_cmd = f"{cmd} --junitxml={shlex.quote(tmp_junit)}"
            try:
                r = subprocess.run(
                    run_cmd,
                    shell=True,
                    cwd=str(self.root),
                    capture_output=True,
                    text=True,
                    timeout=self.timeout,
                    env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
                )
                ok = r.returncode == 0
                # A simple pytest command names each test; a compound one runs
                # unchanged and names nothing; any other command is one id.
                if pytest and simple and junit is not None:
                    if tmp_junit is not None or _written_this_run(junit, before):
                        tests.update(_parse_junit(junit))
                elif not pytest:
                    tests[f"command:{cmd}"] = "passed" if ok else "failed"
                results.append(
                    CheckResult(
                        command=cmd,
                        ok=ok,
                        rc=r.returncode,
                        output=((r.stdout or "") + (r.stderr or "")).strip(),
                    )
                )
                if not ok:
                    all_ok = False
            except subprocess.TimeoutExpired as exc:
                log_exception("orchestration.evaluator.run.timeout", exc)
                if not pytest:
                    tests[f"command:{cmd}"] = "failed"
                results.append(CheckResult(command=cmd, ok=False, rc=-1, output=f"timeout: {exc}"))
                all_ok = False
            except Exception as exc:
                log_exception("orchestration.evaluator.run", exc)
                if not pytest:
                    tests[f"command:{cmd}"] = "failed"
                results.append(CheckResult(command=cmd, ok=False, rc=-1, output=str(exc)))
                all_ok = False
            finally:
                # The report is a temp file outside the repo, always removed.
                if tmp_junit:
                    try:
                        os.remove(tmp_junit)
                    except OSError:
                        pass
        return EvalResult(ok=all_ok, checks=results, weak=weak, tests=tests)
