#!/usr/bin/env python3
"""Merge per-tool galaxy-tool-test results into one results.json.

Usage: merge_tool_test_results.py TOOL_IDS BY_TOOL_DIR OUTPUT

TOOL_IDS lists the requested tool ids, one per line; line n's results are
BY_TOOL_DIR/n.json and the client's exit status BY_TOOL_DIR/n.exit: a
number, followed by "budget" when the run's time budget set the limit, or
"not-started" when the budget ran out first. A tool
with no readable test results gets one synthetic error test, so a pin that
produced nothing shows up in the report instead of silently vanishing.

Exits 1 when no tool produced a real result, after writing OUTPUT, so the
report can still be built and kept for diagnosis.
"""

import json
import sys
from pathlib import Path

# GNU timeout: 124 after its signal, 137 when it had to escalate to SIGKILL.
TIMEOUT_EXITS = (124, 137)


def split_tool_id(pin: str) -> tuple[str, str]:
    """A toolshed pin ends in its version; a built-in id has none."""
    if "/" not in pin:
        return pin, ""
    tool_id, version = pin.rsplit("/", 1)
    return tool_id, version


def read_tests(path: Path) -> tuple[list, str]:
    if not path.is_file():
        return [], "the client wrote no results file"
    try:
        tests = json.loads(path.read_text()).get("tests", [])
    except (ValueError, AttributeError) as error:
        return [], f"the results file is unreadable ({error})"
    if not tests:
        return [], "the results file holds no tests"
    return tests, ""


def describe_exit(path: Path) -> str:
    try:
        words = path.read_text().split()
    except OSError:
        return "exit status unknown"
    if words == ["not-started"]:
        return "not started, the run's time budget ran out"
    try:
        code = int(words[0])
    except (IndexError, ValueError):
        return "exit status unknown"
    if code in TIMEOUT_EXITS:
        return "stopped at the run's time budget" if words[1:] == ["budget"] else "timed out"
    return f"exited {code}"


def missing_result(pin: str, reason: str) -> dict:
    tool_id, version = split_tool_id(pin)
    return {
        "id": f"{tool_id}/{version}-0",
        "has_data": True,
        "data": {
            "tool_id": tool_id,
            "tool_version": version,
            "test_index": 0,
            "status": "error",
            "execution_problem": f"No test results for {pin}: {reason}",
            "infrastructure_error": True,
        },
    }


def merge(pins: list[str], by_tool: Path) -> tuple[list, list[str]]:
    tests, problems = [], []
    for index, pin in enumerate(pins, start=1):
        found, reason = read_tests(by_tool / f"{index}.json")
        if found:
            tests.extend(found)
            continue
        reason = f"galaxy-tool-test {describe_exit(by_tool / f'{index}.exit')}; {reason}"
        problems.append(f"{pin}: {reason}")
        tests.append(missing_result(pin, reason))
    return tests, problems


def report(tests: list) -> dict:
    counts = {"success": 0, "error": 0, "skip": 0, "failure": 0}
    for test in tests:
        status = test.get("data", {}).get("status") if test.get("has_data") else None
        if status in counts:
            counts[status] += 1
    return {
        "version": "0.1",
        "suitename": "Galaxy Tool Tests",
        "results": {
            "total": sum(counts.values()),
            "errors": counts["error"],
            "failures": counts["failure"],
            "skips": counts["skip"],
        },
        "tests": sorted(tests, key=lambda test: test["id"]),
    }


def main(tool_ids: str, by_tool: str, output: str) -> int:
    pins = [line.strip() for line in Path(tool_ids).read_text().splitlines() if line.strip()]
    tests, problems = merge(pins, Path(by_tool))
    merged = report(tests)
    Path(output).write_text(json.dumps(merged))
    for problem in problems:
        print(f"::error::No test results for {problem}")
    real = len(tests) - len(problems)
    print(f"{real} test results from {len(pins) - len(problems)} of {len(pins)} tools; "
          f"{len(problems)} tools without results; totals {merged['results']}")
    if real == 0:
        print("::error::No tool produced a test result")
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    sys.exit(main(*sys.argv[1:]))
