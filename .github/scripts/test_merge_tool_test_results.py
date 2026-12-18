"""Every requested pin is accounted for in the merged report."""

import json
import tempfile
import unittest
from pathlib import Path

import merge_tool_test_results as merge

FASTQC = "toolshed.g2.bx.psu.edu/repos/devteam/fastqc/fastqc/0.74+galaxy1"


def passed(tool_id, version):
    return {"id": f"{tool_id}/{version}-0", "has_data": True,
            "data": {"tool_id": tool_id, "tool_version": version, "status": "success"}}


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.by_tool = self.dir / "by-tool"
        self.by_tool.mkdir()
        self.output = self.dir / "results.json"

    def tearDown(self):
        self.tmp.cleanup()

    def run_merge(self, pins):
        (self.dir / "pins.txt").write_text("\n".join(pins) + "\n")
        code = merge.main(str(self.dir / "pins.txt"), str(self.by_tool), str(self.output))
        return code, json.loads(self.output.read_text())

    def test_no_results_at_all_fails_but_still_writes_the_report(self):
        for index in (1, 2):
            (self.by_tool / f"{index}.exit").write_text("124\n")
        code, report = self.run_merge(["cat1", FASTQC])
        self.assertEqual(code, 1)
        self.assertEqual(report["results"]["total"], 2)
        self.assertEqual(report["results"]["errors"], 2)
        problems = {t["data"]["tool_id"]: t["data"] for t in report["tests"]}
        self.assertEqual(problems["cat1"]["tool_version"], "")
        self.assertEqual(problems["toolshed.g2.bx.psu.edu/repos/devteam/fastqc/fastqc"]["tool_version"],
                         "0.74+galaxy1")
        self.assertIn("timed out", problems["cat1"]["execution_problem"])

    def test_a_missing_pin_among_results_is_an_error_not_a_gap(self):
        (self.by_tool / "1.json").write_text(json.dumps({"tests": [passed("cat1", "1.0.0")]}))
        (self.by_tool / "1.exit").write_text("0")
        (self.by_tool / "2.json").write_text(json.dumps({"tests": []}))
        (self.by_tool / "2.exit").write_text("1")
        (self.by_tool / "3.json").write_text("{not json")
        code, report = self.run_merge(["cat1", FASTQC, "Grep1"])
        self.assertEqual(code, 0)
        self.assertEqual(report["results"], {"total": 3, "errors": 2, "failures": 0, "skips": 0})
        problems = [t["data"]["execution_problem"] for t in report["tests"]
                    if t["data"].get("infrastructure_error")]
        self.assertEqual(len(problems), 2)
        self.assertTrue(any("exited 1" in p and "no tests" in p for p in problems))
        self.assertTrue(any("exit status unknown" in p and "unreadable" in p for p in problems))

    def test_failures_from_a_nonzero_exit_are_kept_as_real_results(self):
        failed = passed("Grep1", "1.0.4")
        failed["data"]["status"] = "failure"
        (self.by_tool / "1.json").write_text(json.dumps({"tests": [failed]}))
        (self.by_tool / "1.exit").write_text("1")
        code, report = self.run_merge(["Grep1"])
        self.assertEqual(code, 0)
        self.assertEqual(report["results"]["failures"], 1)
        self.assertNotIn("infrastructure_error", report["tests"][0]["data"])

    def test_budget_stops_are_named_apart_from_tool_timeouts(self):
        (self.by_tool / "1.json").write_text(json.dumps({"tests": [passed("cat1", "1.0.0")]}))
        (self.by_tool / "1.exit").write_text("0\n")
        (self.by_tool / "2.exit").write_text("124 budget\n")
        (self.by_tool / "3.exit").write_text("not-started\n")
        (self.by_tool / "4.exit").write_text("124\n")
        (self.by_tool / "5.exit").write_text("137 budget\n")
        code, report = self.run_merge(["cat1", FASTQC, "Grep1", "Cut1", "Paste1"])
        self.assertEqual(code, 0)
        problems = {t["data"]["tool_id"]: t["data"]["execution_problem"] for t in report["tests"]
                    if t["data"].get("infrastructure_error")}
        self.assertIn("stopped at the run's time budget",
                      problems["toolshed.g2.bx.psu.edu/repos/devteam/fastqc/fastqc"])
        self.assertIn("not started, the run's time budget ran out", problems["Grep1"])
        self.assertIn("galaxy-tool-test timed out", problems["Cut1"])
        self.assertIn("stopped at the run's time budget", problems["Paste1"])


if __name__ == "__main__":
    unittest.main()
