#!/usr/bin/env python3
"""Choose the tool ids an AnVIL run tests, and record the testable inventory.

Usage: anvil_select_tool_ids.py OUT_LIST LOGS_DIR
Environment: GALAXY_URL (ending in /), KEY, and the run's selection inputs
TOOL_LIST_FILE, RANDOM_TOOL_COUNT, TEST_PAGE_SIZE, TEST_PAGE_NUMBER.

The first mode that applies wins:
  1. TOOL_LIST_FILE: the ids in that file (the nightly passes the pinned
     .github/scheduled-tool-ids.txt). A named file that is missing or empty
     is an error, not a reason to test something else.
  2. RANDOM_TOOL_COUNT > 0: that many ids sampled from tests_summary, minus
     .github/excluded-tool-ids.txt.
  3. TEST_PAGE_SIZE > 0: page TEST_PAGE_NUMBER (from 0) of tests_summary's
     ids, in the order the server returns them.
  4. Otherwise every id in tests_summary.

Always fetches tests_summary into LOGS_DIR/testable-tool-ids.txt, the run's
inventory. Only modes 2-4 need it to choose; mode 1 goes ahead without it.
"""

import os
import random
import sys
import time
from pathlib import Path

import requests

EXCLUDED_FILE = Path(__file__).resolve().parents[1] / "excluded-tool-ids.txt"


def read_list(path: Path) -> list[str]:
    """Ids one per line; blank lines and `#` comments skipped, inner spaces kept."""
    ids = []
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            ids.append(stripped)
    return ids


def fetch_testable(galaxy_url: str, key: str) -> list[str]:
    for attempt in range(1, 4):
        try:
            response = requests.get(
                f"{galaxy_url}api/tools/tests_summary",
                headers={"x-api-key": key},
                timeout=600,
            )
            response.raise_for_status()
            return list(response.json())
        except (requests.RequestException, ValueError) as error:
            print(f"tests_summary attempt {attempt}/3 failed: {error}")
            if attempt < 3:
                time.sleep(30)
    return []


def select(
    testable: list[str],
    list_file: str,
    random_count: int,
    page_size: int,
    page_number: int,
    excluded: list[str],
    rng: random.Random,
) -> tuple[list[str], str]:
    if list_file:
        path = Path(list_file)
        ids = read_list(path) if path.is_file() else []
        if not ids:
            raise ValueError(f"{list_file} is missing or lists no tool ids")
        return ids, f"the {len(ids)} tool ids in {list_file}"
    if not testable:
        raise ValueError("tests_summary is unavailable, and every mode but a list file needs it")
    if random_count > 0:
        pool = [i for i in testable if not any(pattern in i for pattern in excluded)]
        if not pool:
            raise ValueError("every testable tool is excluded")
        ids = rng.sample(pool, min(random_count, len(pool)))
        return ids, (f"{len(ids)} tool ids sampled from {len(pool)} testable "
                     f"({len(testable) - len(pool)} excluded)")
    if page_size > 0:
        if page_number < 0:
            raise ValueError(f"page number {page_number} is negative")
        ids = testable[page_size * page_number:page_size * (page_number + 1)]
        if not ids:
            raise ValueError(f"page {page_number} of {page_size} is past the end of {len(testable)} tools")
        return ids, f"page {page_number} ({len(ids)} tool ids) of {len(testable)} testable"
    return list(testable), f"all {len(testable)} testable tool ids"


def main(out_list: str, logs_dir: str) -> int:
    environment = os.environ
    testable = fetch_testable(environment["GALAXY_URL"], environment["KEY"])
    logs = Path(logs_dir)
    logs.mkdir(parents=True, exist_ok=True)
    if testable:
        (logs / "testable-tool-ids.txt").write_text("".join(f"{i}\n" for i in testable))
    else:
        print("::warning::Could not fetch tests_summary; this run records no testable inventory")
    try:
        ids, description = select(
            testable,
            environment.get("TOOL_LIST_FILE", ""),
            int(environment.get("RANDOM_TOOL_COUNT") or 0),
            int(environment.get("TEST_PAGE_SIZE") or 0),
            int(environment.get("TEST_PAGE_NUMBER") or 0),
            read_list(EXCLUDED_FILE),
            random.Random(),
        )
    except ValueError as error:
        print(f"::error::{error}")
        return 1
    Path(out_list).write_text("".join(f"{i}\n" for i in ids))
    print(f"Testing {description}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    sys.exit(main(*sys.argv[1:]))
