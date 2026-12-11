"""Per-run records and the index rebuild, without touching the bucket."""

import json
import tempfile
import unittest
from pathlib import Path

import anvil_reports_bucket as bucket
import anvil_run_records as records


def write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))


def cell(failed=0):
    return {"status": "fail" if failed else "pass", "versions": ["1"], "tests_attempted": 2,
            "tests_passed": 2 - failed, "tests_failed": failed, "tests_errored": 0}


class Fixture:
    """A repo layout with two runs, as the report generators leave it."""

    RUNS = ("anvil-test-ci-261201-010000", "anvil-test-ci-261202-010000")

    def __init__(self, root: Path):
        first, second = self.RUNS
        write(root / "docs/raster-data/manifest.json", [
            {"run_id": r, "results_html_url": f"https://example.org/tool-tests/{r}/results.html"}
            for r in self.RUNS
        ])
        write(root / "docs/raster-data/matrix.json", {
            "tools": ["repos/x/b", "repos/x/a"], "runs": list(self.RUNS),
            "cells": {"repos/x/a": {first: cell(), second: cell(1)}, "repos/x/b": {second: cell()}},
        })
        for run_id in self.RUNS:
            write(root / f"docs/raster-data/runs/{run_id}/detail.json", {"repos/x/a": {"1": []}})
            write(root / f"docs/tool-tests/{run_id}/results.html", "<html></html>")
        write(root / "docs/cost-data/costs.json", {"runs": [
            {"run_id": second, "timestamp": "2026-12-02"}, {"run_id": first, "timestamp": "2026-12-01"},
        ]})
        write(root / "docs/deploy-data/galaxy-startup-stages.json", {"runs": [
            {"run_id": first, "stages": [], "log_url": "https://example.org/log"},
        ]})
        write(root / "docs/analysis-data/brief-summary.json", {"summaries": {second: {"summary": "s"}}})
        log = root / f"reports/anvil/deployments/{second}/ansible-output.log"
        write(log, (
            "TASK [first] ***\n"
            "Wednesday 02 December 2026  01:00:00 +0000 (0:00:00.010)  0:00:00.010 ***\n"
            "TASK [second] ***\n"
            "Wednesday 02 December 2026  01:00:05 +0000 (0:00:05.000)  0:00:05.010 ***\n"
            "TASK [third] ***\n"
            "Wednesday 02 December 2026  01:00:07 +0000 (0:00:02.000)  0:00:07.010 ***\n"
        ))
        write(root / f"reports/anvil/tool-tests/{second}/results.json", {"tests": []})


class RecordsAndRebuildTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        Fixture(self.root)
        self.out = Path(self.tmp.name) / "records"
        sources = records.Sources(self.root, stage_history=False)
        for run_id in sorted(sources.all_run_ids()):
            records.write_run(sources, run_id, self.out, None, with_inventory=False)
            write(self.out / "runs" / run_id / "complete.json", {})

    def tearDown(self):
        self.tmp.cleanup()

    def test_records_hold_bucket_paths_and_full_deploy_durations(self):
        first, second = Fixture.RUNS
        entries = json.loads((self.out / "runs" / second / "entries.json").read_text())
        self.assertEqual(entries["raster_manifest"]["results_html_url"], f"runs/{second}/results.html")
        self.assertEqual(entries["deploy_task_durations"], {"first": 5.0, "second": 2.0})
        startup = json.loads((self.out / "runs" / first / "entries.json").read_text())["startup_stages"]
        self.assertNotIn("log_url", startup)
        self.assertTrue((self.out / "raw" / second / "results/results.json").is_file())
        self.assertEqual((self.out / "runs" / second / "brief.json").exists(), True)
        self.assertEqual((self.out / "runs" / first / "brief.json").exists(), False)
        signals = json.loads((self.out / "runs" / second / "signals.json").read_text())
        self.assertEqual(set(signals), {"deployment_versions", "queuepool_timeout_count"})
        self.assertFalse((self.out / "runs" / first / "signals.json").exists())

    def test_failed_deploy_is_recorded_without_test_results(self):
        run_id = "anvil-test-ci-261205-010000"
        failure = {"status": "failure", "duration_seconds": 42, "vm_launched": False}
        sources = records.Sources(self.root, stage_history=False)
        records.write_run(sources, run_id, self.out, failure, with_inventory=False)
        entries = json.loads((self.out / "runs" / run_id / "entries.json").read_text())
        self.assertEqual(entries, {"deployment": failure})
        write(self.out / "runs" / run_id / "complete.json", {})
        gen = Path(self.tmp.name) / "gen"
        built = bucket.build_generation(self.out / "runs", gen, raw=set())
        self.assertIn(run_id, built)
        manifest = json.loads((gen / "raster-data/manifest.json").read_text())
        self.assertNotIn(run_id, [m["run_id"] for m in manifest])

    def test_rebuild_reads_records_only(self):
        first, second = Fixture.RUNS
        gen = Path(self.tmp.name) / "gen"
        built = bucket.build_generation(self.out / "runs", gen, raw=set())
        self.assertEqual(built, list(Fixture.RUNS))

        matrix = json.loads((gen / "raster-data/matrix.json").read_text())
        self.assertEqual(matrix["tools"], ["repos/x/a", "repos/x/b"])
        self.assertEqual(matrix["cells"]["repos/x/a"], {first: cell(), second: cell(1)})
        costs = json.loads((gen / "cost-data/costs.json").read_text())["runs"]
        self.assertEqual([r["run_id"] for r in costs], [first, second])
        stages = json.loads((gen / "deploy-data/stages.json").read_text())["runs"]
        self.assertEqual([r["run_id"] for r in stages], [second])
        self.assertNotIn("log_url", stages[0])
        briefs = json.loads((gen / "analysis-data/brief-summary.json").read_text())["summaries"]
        self.assertEqual(list(briefs), [second])
        self.assertTrue((gen / "analysis-data/analysis.json").is_file())

    def test_log_links_only_while_raw_log_exists(self):
        _, second = Fixture.RUNS
        gen = Path(self.tmp.name) / "gen"
        bucket.build_generation(self.out / "runs", gen, raw={f"raw/{second}/logs/ansible-output.log"})
        stages = json.loads((gen / "deploy-data/stages.json").read_text())["runs"]
        self.assertEqual(stages[0]["log_url"], f"raw/{second}/logs/ansible-output.log")

    def test_incomplete_runs_are_invisible(self):
        first, second = Fixture.RUNS
        (self.out / "runs" / second / "complete.json").unlink()
        gen = Path(self.tmp.name) / "gen"
        self.assertEqual(bucket.build_generation(self.out / "runs", gen, raw=set()), [first])
        manifest = json.loads((gen / "raster-data/manifest.json").read_text())
        self.assertEqual([m["run_id"] for m in manifest], [first])


class OtherInstanceTest(unittest.TestCase):
    def test_records_read_the_instance_reports_and_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, out = Path(tmp) / "repo", Path(tmp) / "records"
            run_id = "cfde-tool-tests-261206-120000"
            write(root / "docs/raster-data/manifest.json", [{"run_id": run_id}])
            write(root / "docs/raster-data/matrix.json", {"cells": {"repos/x/a": {run_id: cell()}}})
            write(root / f"docs/tool-tests/{run_id}/results.html", "<html></html>")
            write(root / f"reports/cfde/tool-tests/{run_id}/results.json", {"tests": []})
            write(root / "reports/anvil/tool-tests/anvil-test-ci-261206-010000/results.json", {})

            sources = records.Sources(root, stage_history=False, instance="cfde")
            self.assertEqual(sources.all_run_ids(), {run_id})
            records.write_run(sources, run_id, out, None, with_inventory=False)
            entries = json.loads((out / "runs" / run_id / "entries.json").read_text())
            self.assertEqual(entries["raster_manifest"]["results_html_url"], f"runs/{run_id}/results.html")
            self.assertTrue((out / "raw" / run_id / "results/results.json").is_file())


class UploadStagingTest(unittest.TestCase):
    def test_logs_are_staged_apart_so_browsers_display_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp) / "src/raw/r/logs"
            for name in ("ansible.log", "probe.jsonl", "results.json", "web.log.gz"):
                write(logs / name, "x")
            staged = bucket.stage_for_upload(Path(tmp) / "src", Path(tmp) / "stage")
            names = [sorted(p.name for p in tree.rglob("*") if p.is_file()) for tree in staged]
            self.assertEqual(names, [["results.json"], ["ansible.log", "probe.jsonl"], ["web.log.gz"]])


class RunOrderTest(unittest.TestCase):
    def test_indexes_list_runs_in_time_order_whatever_their_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs, gen = Path(tmp) / "runs", Path(tmp) / "gen"
            older, newer = "anvil-test-zz-261201-010000", "anvil-test-aa-261202-010000"
            for run_id in (older, newer):
                write(runs / run_id / "entries.json", {
                    "raster_manifest": {"run_id": run_id},
                    "raster_cells": {"repos/x/a": cell()},
                    "startup_stages": {"run_id": run_id, "stages": []},
                })
                write(runs / run_id / "complete.json", {})
            self.assertEqual(bucket.build_generation(runs, gen, raw=set()), [older, newer])
            matrix = json.loads((gen / "raster-data/matrix.json").read_text())
            self.assertEqual(matrix["runs"], [older, newer])
            startup = json.loads((gen / "deploy-data/galaxy-startup-stages.json").read_text())["runs"]
            self.assertEqual([r["run_id"] for r in startup], [older, newer])


class LatestInventoryTest(unittest.TestCase):
    def test_orders_runs_by_timestamp_not_prefix(self):
        older_ci, newer_dispatch = "anvil-test-ci-261203-050000", "anvil-test-ea-261204-050000"
        self.assertEqual(bucket.newer_inventory([older_ci, newer_dispatch], ""), newer_dispatch)
        self.assertIsNone(bucket.newer_inventory(["anvil-test-zz-261201-050000"], older_ci))

    def test_never_moves_backwards_or_sideways(self):
        current = "anvil-test-ci-261204-050000"
        self.assertIsNone(bucket.newer_inventory([current], current))
        self.assertIsNone(bucket.newer_inventory([], current))
        self.assertEqual(bucket.newer_inventory(["anvil-test-ci-261205-050000"], current),
                         "anvil-test-ci-261205-050000")


class RunIdValidationTest(unittest.TestCase):
    def test_rejects_empty_and_unstamped_ids(self):
        self.assertFalse(records.RUN_ID_RE.match(""))
        self.assertFalse(records.RUN_ID_RE.match("anvil-test-ci"))
        self.assertTrue(records.RUN_ID_RE.match("anvil-test-ci-261204-062741"))


if __name__ == "__main__":
    unittest.main()
