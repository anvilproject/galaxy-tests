"""Fetch a live Galaxy's tool inventory for the version bump.

Writes the two files the bump reads, in the format AnVIL's runs store:

    installed-tool-ids.txt  every tool id the server has (api/tools)
    testable-tool-ids.txt   the installed versions of the pinned tools
                            whose test cases the server returns

For a server that cannot answer api/tools/tests_summary: CFDE's holds a
web worker for ~10 minutes and then 502s. The per-tool test_data API it
replaces is the one the tests themselves use, and needs no key. Only
the pin itself and newer versions of it are checked, which is all a
bump can choose between (on CFDE ~300 calls for 257 pins, not ~1,100).

Usage: fetch_live_tool_inventory.py GALAXY_URL PINNED_LIST OUT_DIR
"""

import sys
import time
import urllib.parse
from pathlib import Path

import requests
from anvil_bump_scheduled_tool_versions import version_key
from packaging.version import InvalidVersion

ATTEMPTS = 3


def get_json(url: str):
    """GET with retries. requests, not urllib: CFDE's chain ends at a root
    the runner's OpenSSL store does not hold, but certifi does."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            response = requests.get(url, timeout=120)
            if response.status_code < 500 and response.status_code != 429:
                response.raise_for_status()
                return response.json()
            if attempt == ATTEMPTS:
                response.raise_for_status()
        except (requests.ConnectionError, requests.Timeout):
            if attempt == ATTEMPTS:
                raise
        time.sleep(10 * attempt)


def read_ids(path: Path) -> list[str]:
    lines = (line.strip() for line in path.read_text().splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def candidates(pin: str, installed: list[str]) -> list[str]:
    """The pin and its newer installed versions; a built-in has only itself.

    Where versions cannot be ordered, every installed version is kept, so
    the bump can report the ordering as undecidable rather than miss it.
    """
    if "/" not in pin:
        return [pin] if pin in installed else []
    prefix, _, pinned = pin.rpartition("/")
    prefix += "/"
    versions = [tool_id for tool_id in installed
                if tool_id.startswith(prefix) and "/" not in tool_id[len(prefix):]]
    try:
        floor = version_key(pinned)
        return [tool_id for tool_id in versions
                if version_key(tool_id[len(prefix):]) >= floor]
    except InvalidVersion:
        return versions


def main(galaxy_url: str, pinned_path: str, out_dir: str) -> None:
    base = galaxy_url.rstrip("/") + "/api/tools"
    installed = [tool["id"] for tool in get_json(f"{base}?in_panel=false")]
    testable = []
    for pin in read_ids(Path(pinned_path)):
        for tool_id in candidates(pin, installed):
            if get_json(f"{base}/{urllib.parse.quote(tool_id, safe='')}/test_data"):
                testable.append(tool_id)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "installed-tool-ids.txt").write_text("".join(f"{t}\n" for t in sorted(installed)))
    (out / "testable-tool-ids.txt").write_text("".join(f"{t}\n" for t in sorted(set(testable))))
    print(f"{len(installed)} installed; {len(set(testable))} testable versions of the pinned tools")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    main(*sys.argv[1:])
