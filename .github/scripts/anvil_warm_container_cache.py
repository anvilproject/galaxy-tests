#!/usr/bin/env python3
"""Fill Galaxy's cached biocontainers listing before the tool tests start.

Galaxy's mulled container resolver lists all of quay.io's biocontainers
namespace (about 150 sequential API pages) before it resolves a tool's
image, and caches the list. Nothing serializes the first fill, so when
the tests start every job-handler thread that misses the cache runs its
own listing at once. If a page then takes over 12 s, Galaxy runs that job
in its own image instead of the tool's, and the test fails with "command
not found". Resolving one tool through the admin API first fills the
shared cache with a single listing.

Usage: anvil_warm_container_cache.py TOOL_LIST_FILE
Reads GALAXY_URL and KEY (an admin API key) from the environment. Exits 0
even when warming fails, after printing a workflow warning: the tests
should run either way.
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request

ATTEMPTS = 4
REQUEST_TIMEOUT_SECONDS = 300
RETRY_DELAY_SECONDS = 60


def resolve_with_mulled(galaxy_url: str, key: str, tool_id: str) -> dict:
    query = urllib.parse.urlencode(
        {"tool_ids": tool_id, "container_type": "docker", "resolver_type": "mulled"}
    )
    request = urllib.request.Request(
        f"{galaxy_url.rstrip('/')}/api/container_resolvers/toolbox?{query}",
        headers={"x-api-key": key},
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        results = json.load(response)
    return results[0]["status"] if results else {}


def main() -> int:
    with open(sys.argv[1]) as tool_list:
        tool_id = next(line.strip() for line in tool_list if line.strip())
    galaxy_url, key = os.environ["GALAXY_URL"], os.environ["KEY"]
    for attempt in range(1, ATTEMPTS + 1):
        started = time.monotonic()
        try:
            status = resolve_with_mulled(galaxy_url, key, tool_id)
        except Exception as error:  # noqa: BLE001 - any failure means retry
            status = {"error": repr(error)}
        elapsed = time.monotonic() - started
        image = status.get("environment_path")
        print(f"attempt {attempt}: {elapsed:.0f}s {image or status}")
        if image:
            return 0
        if attempt < ATTEMPTS:
            time.sleep(RETRY_DELAY_SECONDS)
    print(
        f"::warning::Could not resolve {tool_id}'s container in {ATTEMPTS} tries; "
        "the tests start with Galaxy's biocontainers listing uncached."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
