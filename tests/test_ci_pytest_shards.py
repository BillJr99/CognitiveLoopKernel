"""The CI shard split covers every test file once, and the summary rejects a bad run."""

import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.ci_pytest_shards import (  # noqa: E402
    SLOW_FILE,
    SLOW_NODE,
    assign,
    check_shards,
    collected_count,
    junit_totals,
    list_test_files,
    shard_args,
)


def _junit(tests: int, failures: int = 0, errors: int = 0) -> str:
    return (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<testsuite tests="{tests}" failures="{failures}" errors="{errors}"></testsuite>'
    )


def test_real_tree_is_a_partition():
    files = list_test_files(ROOT)
    expect = sorted(path.relative_to(ROOT).as_posix() for path in files)
    args = shard_args(files, ROOT, 4)
    assert args[0] == [SLOW_NODE]
    file_args = []
    deselects = []
    for tokens in args[1:]:
        for token in tokens:
            if token.startswith("--deselect="):
                deselects.append(token)
            else:
                file_args.append(token)
    assert sorted(file_args) == expect
    assert len(file_args) == len(set(file_args))
    assert deselects == [f"--deselect={SLOW_NODE}"]
    assert SLOW_FILE in file_args


def test_two_shards_keep_the_slow_node_alone():
    files = list_test_files(ROOT)
    expect = sorted(path.relative_to(ROOT).as_posix() for path in files)
    args = shard_args(files, ROOT, 2)
    assert len(args) == 2
    assert args[0] == [SLOW_NODE]
    assert args[1][0] == f"--deselect={SLOW_NODE}"
    assert sorted(args[1][1:]) == expect


def test_pytest_file_patterns_are_both_included(tmp_path: Path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_a.py").write_text("a", encoding="utf-8")
    (tests / "b_test.py").write_text("b", encoding="utf-8")
    (tests / "conftest.py").write_text("c", encoding="utf-8")
    names = sorted(path.name for path in list_test_files(tmp_path))
    assert names == ["b_test.py", "test_a.py"]


def test_largest_file_lands_on_the_first_empty_shard(tmp_path: Path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_big.py").write_text("x" * 50, encoding="utf-8")
    (tests / "test_small.py").write_text("x", encoding="utf-8")
    groups = assign(list_test_files(tmp_path), tmp_path, 2)
    assert groups[0] == ["tests/test_big.py"]
    assert groups[1] == ["tests/test_small.py"]


def test_collected_count_reads_pytest_formats():
    assert collected_count("tests/test_a.py::test_one\n2 tests collected in 0.01s\n") == 2
    assert collected_count("1 test collected in 0.01s\n") == 1
    assert collected_count("collected 4 items in 0.02s\n") == 4
    assert collected_count("tests/test_a.py: 2\ntests/test_b.py: 5\n") == 7
    assert collected_count("tests/test_a.py::test_one\ntests/test_a.py::test_two\n") == 2
    with pytest.raises(ValueError):
        collected_count("no tests collected\n")


def test_check_shards_accepts_a_complete_run(tmp_path: Path):
    for i, count in enumerate((3, 4)):
        folder = tmp_path / f"shard-{i}"
        folder.mkdir()
        (folder / "shard-results.xml").write_text(_junit(count), encoding="utf-8")
    assert check_shards(tmp_path, 2, 7) is None


def test_check_shards_rejects_a_short_or_failed_run(tmp_path: Path):
    folder = tmp_path / "shard-0"
    folder.mkdir()
    (folder / "shard-results.xml").write_text(_junit(1, failures=1), encoding="utf-8")
    assert check_shards(tmp_path, 2, 1) == "found 1 shard results, want 2"
    other = tmp_path / "shard-1"
    other.mkdir()
    (other / "shard-results.xml").write_text(_junit(1), encoding="utf-8")
    assert check_shards(tmp_path, 2, 2) == "failures=1 errors=0"
    (folder / "shard-results.xml").write_text(_junit(1), encoding="utf-8")
    assert check_shards(tmp_path, 2, 9) == "ran 2 tests, collected 9"


def test_image_cache_warm_is_only_shard_zero():
    text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert text.count("cache-to: type=gha,scope=clk-image,mode=max,ignore-error=true") == 1
    assert "if: matrix.shard == 0 && matrix.python-version == '3.11'" in text
    assert "if: matrix.shard == 0 && matrix.python-version != '3.11'" in text
    assert "if: matrix.shard == 0\n        id: buildx" in text
    shard_job = text.split("  test-mission:", 1)[0]
    assert shard_job.count("if: matrix.shard == 0\n") == 2


def test_junit_totals_reads_a_testsuites_root(tmp_path: Path):
    path = tmp_path / "shard-results.xml"
    path.write_text(
        textwrap.dedent(
            """\
            <?xml version="1.0" encoding="utf-8"?>
            <testsuites>
              <testsuite tests="2" failures="0" errors="1"></testsuite>
              <testsuite tests="3" failures="1" errors="0"></testsuite>
            </testsuites>
            """
        ),
        encoding="utf-8",
    )
    assert junit_totals(path) == (5, 1, 1)
