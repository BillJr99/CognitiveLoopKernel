"""Slice 2a: the gate names each test, so slice 2b can refuse a change that breaks one."""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

from clk_harness.orchestration.evaluator import (
    EvalResult,
    Evaluator,
    _parse_junit,
    regressions,
)

PY = f"{sys.executable} -m pytest -q -p no:cacheprovider"


def project(root: Path, body: str) -> Path:
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests" / "test_x.py").write_text(textwrap.dedent(body))
    return root


def named(result: EvalResult, suffix: str) -> str:
    return [k for k in result.tests if k.endswith(suffix)]


def test_a_passing_test_is_named(tmp_path):
    root = project(tmp_path, """
        def test_ok():
            assert True
    """)
    r = Evaluator(root, default_checks=[PY]).run()
    assert r.ok
    assert len(named(r, "test_ok")) == 1
    assert r.tests[named(r, "test_ok")[0]] == "passed"


def test_a_failing_test_is_named(tmp_path):
    root = project(tmp_path, """
        def test_bad():
            assert False
    """)
    r = Evaluator(root, default_checks=[PY]).run()
    assert not r.ok
    assert len(named(r, "test_bad")) == 1
    assert r.tests[named(r, "test_bad")[0]] == "failed"


def test_parametrised_ids_keep_the_parameters(tmp_path):
    root = project(tmp_path, """
        import pytest

        @pytest.mark.parametrize("n", [1, 2])
        def test_p(n):
            assert n > 0
    """)
    r = Evaluator(root, default_checks=[PY]).run()
    assert r.ok
    assert any("[1]" in k for k in r.tests)
    assert any("[2]" in k for k in r.tests)


def test_a_timeout_is_a_failed_command(tmp_path):
    r = Evaluator(tmp_path, default_checks=["sleep 5"], timeout=1).run()
    assert not r.ok
    assert r.tests == {"command:sleep 5": "failed"}
    assert r.checks[0].rc == -1


def test_a_broken_junit_gives_no_tests(tmp_path):
    p = tmp_path / "bad.xml"
    p.write_text("<testsuite><testcase")
    assert _parse_junit(str(p)) == {}


def test_a_missing_junit_gives_no_tests():
    assert _parse_junit(None) == {}
    assert _parse_junit("/nonexistent/junit.xml") == {}


def test_a_doctype_is_refused(tmp_path):
    p = tmp_path / "evil.xml"
    p.write_text(
        '<?xml version="1.0"?><!DOCTYPE testsuite [<!ENTITY x "y">]>'
        '<testsuite><testcase classname="a" name="b"/></testsuite>'
    )
    assert _parse_junit(str(p)) == {}


def test_an_oversized_junit_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("clk_harness.orchestration.evaluator.JUNIT_MAX_BYTES", 10)
    p = tmp_path / "big.xml"
    p.write_text('<testsuite><testcase classname="a" name="b"/></testsuite>')
    assert _parse_junit(str(p)) == {}


def test_the_users_own_junitxml_is_kept(tmp_path):
    root = project(tmp_path, """
        def test_ok():
            assert True
    """)
    out = tmp_path / "mine.xml"
    r = Evaluator(root, default_checks=[f"{PY} --junitxml={out}"]).run()
    assert r.ok
    assert any(v == "passed" for v in r.tests.values())
    assert out.is_file()


def test_a_non_pytest_command_is_one_id(tmp_path):
    ok = Evaluator(tmp_path, default_checks=["true"]).run()
    assert ok.ok
    assert ok.tests == {"command:true": "passed"}
    bad = Evaluator(tmp_path, default_checks=["false"]).run()
    assert not bad.ok
    assert bad.tests == {"command:false": "failed"}


def test_the_repo_tree_is_unchanged_after_a_run(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, env=env)
    project(root, """
        def test_ok():
            assert True
    """)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "x"], cwd=root, check=True, env=env)
    before = subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True).stdout
    r = Evaluator(root, default_checks=[PY]).run()
    after = subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True).stdout
    assert r.ok
    assert before == after == ""


def test_regressions_name_failed_skipped_and_missing():
    before = EvalResult(ok=True, tests={"a::b": "passed", "a::c": "passed", "a::d": "passed", "a::e": "failed"})
    after = EvalResult(ok=False, tests={"a::b": "failed", "a::c": "skipped", "a::e": "failed"})
    assert regressions(before, after) == ["a::b", "a::c", "a::d"]


def test_a_compound_command_is_run_unchanged(tmp_path):
    root = project(tmp_path, """
        def test_ok():
            assert True
    """)
    (root / "test_a.py").write_text("# present\n", encoding="utf-8")
    r = Evaluator(root, default_checks=[f"{PY} && ls test_a.py"]).run()
    assert r.ok
    assert r.tests == {}


def test_a_stale_user_junit_is_not_a_pass(tmp_path):
    root = project(tmp_path, """
        def test_ok():
            assert True
    """)
    stale = root / "stale.xml"
    stale.write_text('<testsuite><testcase classname="a" name="b"/></testsuite>', encoding="utf-8")
    r = Evaluator(root, default_checks=[f"{PY} missing_test_file.py --junitxml=stale.xml"]).run()
    assert not r.ok
    assert r.tests == {}
    assert stale.is_file()


def test_failed_beats_skipped_and_a_duplicate_id_keeps_the_worst(tmp_path):
    p = tmp_path / "m.xml"
    p.write_text(
        '<testsuite>'
        '<testcase classname="a" name="b"><skipped/><failure/></testcase>'
        '<testcase classname="a" name="c"><skipped/></testcase>'
        '<testcase classname="a" name="c"><failure/></testcase>'
        '</testsuite>',
        encoding="utf-8",
    )
    assert _parse_junit(str(p)) == {"a::b": "failed", "a::c": "failed"}
