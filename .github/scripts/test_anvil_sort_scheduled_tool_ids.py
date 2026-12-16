"""The routing sort reads recent run times from the reports bucket."""

import contextlib
import importlib.util
import io
from pathlib import Path
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parent
TOOL = "toolshed.g2.bx.psu.edu/repos/owner/repo/tool"


def load_sort():
    spec = importlib.util.spec_from_file_location("sort", SCRIPTS / "anvil_sort_scheduled_tool_ids.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def results(seconds):
    return {"tests": [{"data": {"tool_id": TOOL, "status": "success", "time_seconds": seconds}}]}


class MeasuredDurationsTest(unittest.TestCase):
    def test_uses_only_the_newest_runs_in_the_manifest(self):
        sort = load_sort()
        documents = {
            f"{sort.REPORTS_URL}/index/current.json": {"generation": "gen1"},
            f"{sort.REPORTS_URL}/index/gen/gen1/raster-data/manifest.json": [
                {"run_id": f"run-{index}"} for index in range(5)
            ],
        }
        for index in range(5):
            # The oldest runs are the slowest, so reading them would show.
            documents[f"{sort.REPORTS_URL}/raw/run-{index}/results/results.json"] = results(100 - index)
        with patch.object(sort, "fetch_json", side_effect=documents.__getitem__):
            durations = sort.measured_durations()
        self.assertEqual(durations, {sort.unversioned(TOOL + "/1.0"): 98})

    def test_unreachable_bucket_falls_back_to_routing(self):
        sort = load_sort()
        with patch.object(sort, "fetch_json", side_effect=OSError("offline")):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(sort.measured_durations(), {})
        self.assertIn("cannot read the run index", output.getvalue())

    def test_run_without_results_is_skipped(self):
        sort = load_sort()

        def fetch(url):
            if url.endswith("current.json"):
                return {"generation": "gen1"}
            if url.endswith("manifest.json"):
                return [{"run_id": "missing"}, {"run_id": "present"}]
            if "/missing/" in url:
                raise OSError("404")
            return results(7)

        with patch.object(sort, "fetch_json", side_effect=fetch):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                durations = sort.measured_durations()
        self.assertEqual(list(durations.values()), [7])
        self.assertIn("skipping missing", output.getvalue())


if __name__ == "__main__":
    unittest.main()
