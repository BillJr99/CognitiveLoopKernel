#!/usr/bin/env python3
"""Split tests/ into shards and check that the shards ran the whole suite.

CI keeps the job names "test (3.11)" and "test (3.12)" as the summaries.
The shard jobs run the files. Each test file is in one shard. The summary
fails when a shard result is missing, a test failed, or the number run is
not the number collected.
"""

from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# Verbose pytest: "2 tests collected" or "collected 2 items".
# Quiet pytest (--collect-only -q): "tests/test_a.py: 2", or one node id per line.
_COLLECTED_LINE = re.compile(r"(?m)^(?:(\d+) tests? collected|collected (\d+) items?)\b")
_FILE_COUNT = re.compile(r"(?m)^.+\.py:\s+(\d+)\s*$")


def list_test_files(root: Path) -> list[Path]:
    base = root / "tests"
    files = [
        p
        for p in base.rglob("*.py")
        if p.is_file() and (p.name.startswith("test_") or p.name.endswith("_test.py"))
    ]
    files.sort(key=lambda p: p.relative_to(root).as_posix())
    return files


def assign(files: list[Path], root: Path, shards: int) -> list[list[str]]:
    """Put the largest files on the lightest shard. Paths are relative."""
    if shards < 1:
        raise ValueError("shards must be >= 1")
    sized = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        sized.append((path.stat().st_size, rel))
    sized.sort(key=lambda item: (-item[0], item[1]))
    groups: list[list[str]] = [[] for _ in range(shards)]
    loads = [0] * shards
    for size, rel in sized:
        index = min(range(shards), key=lambda i: (loads[i], i))
        groups[index].append(rel)
        loads[index] += size
    for group in groups:
        group.sort()
    return groups


def collected_count(text: str) -> int:
    verbose = [int(a or b) for a, b in _COLLECTED_LINE.findall(text)]
    if verbose:
        return verbose[-1]
    file_counts = [int(n) for n in _FILE_COUNT.findall(text)]
    if file_counts:
        return sum(file_counts)
    nodes = [line for line in text.splitlines() if ".py::" in line]
    if nodes:
        return len(nodes)
    raise ValueError("no pytest collected count")


def junit_totals(path: Path) -> tuple[int, int, int]:
    root = ET.parse(path).getroot()
    nodes = [root] if root.tag == "testsuite" else root.findall("testsuite")
    tests = failures = errors = 0
    for node in nodes:
        tests += int(node.attrib.get("tests", "0"))
        failures += int(node.attrib.get("failures", "0"))
        errors += int(node.attrib.get("errors", "0"))
    return tests, failures, errors


def check_shards(directory: Path, shards: int, collected: int) -> str | None:
    xmls = sorted(directory.glob("*/shard-results.xml"))
    if len(xmls) != shards:
        return f"found {len(xmls)} shard results, want {shards}"
    tests = failures = errors = 0
    for xml in xmls:
        part_tests, part_failures, part_errors = junit_totals(xml)
        tests += part_tests
        failures += part_failures
        errors += part_errors
    if failures or errors:
        return f"failures={failures} errors={errors}"
    if tests == 0 or tests != collected:
        return f"ran {tests} tests, collected {collected}"
    print(f"TESTS ran={tests} collected={collected} failures=0 errors=0")
    return None


# Measured on run 51414831904, test (3.11): this one call was 182s of the 4m52s
# unit step. It builds a Docker image. It runs alone so the other files are not
# stuck behind it.
SLOW_NODE = "tests/test_run_scripts.py::test_docker_run_sees_only_work_and_entrypoint_starts"
SLOW_FILE = "tests/test_run_scripts.py"


def shard_args(files: list[Path], root: Path, shards: int) -> list[list[str]]:
    """Shard 0 is only the slow docker test. The other shards split the files."""
    if shards < 2:
        raise ValueError("shards must be >= 2")
    groups = assign(files, root, shards - 1)
    owners = [i for i, group in enumerate(groups) if SLOW_FILE in group]
    if len(owners) != 1:
        raise ValueError(f"{SLOW_FILE} is not in exactly one shard")
    owner = owners[0]
    args = [[SLOW_NODE]]
    for i, group in enumerate(groups):
        tokens = list(group)
        if i == owner:
            tokens = [f"--deselect={SLOW_NODE}"] + tokens
        if not tokens:
            raise ValueError(f"shard {i + 1} has no test files")
        args.append(tokens)
    return args


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _cmd_paths(args: argparse.Namespace) -> int:
    if args.shard < 0 or args.shard >= args.shards:
        print(f"shard {args.shard} is outside 0..{args.shards - 1}", file=sys.stderr)
        return 2
    try:
        paths = shard_args(list_test_files(_repo_root()), _repo_root(), args.shards)[args.shard]
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print("\n".join(paths))
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    try:
        collected = collected_count(Path(args.collected).read_text(encoding="utf-8"))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    problem = check_shards(Path(args.results), args.shards, collected)
    if problem:
        print(problem, file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    paths = sub.add_parser("paths", help="print the test files for one shard")
    paths.add_argument("--shards", type=int, required=True)
    paths.add_argument("--shard", type=int, required=True)
    paths.set_defaults(func=_cmd_paths)

    check = sub.add_parser("check", help="fail unless the shard results match collection")
    check.add_argument("--shards", type=int, required=True)
    check.add_argument("--collected", required=True, help="pytest --collect-only output")
    check.add_argument("results", help="directory of */shard-results.xml")
    check.set_defaults(func=_cmd_check)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
