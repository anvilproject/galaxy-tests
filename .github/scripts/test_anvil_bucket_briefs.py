"""Which runs get a brief at rebuild time, and what the brief reads."""

import json
import tempfile
import unittest
from pathlib import Path

import anvil_bucket_briefs as briefs


def write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


class EligibleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runs = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def brief(self, run_id):
        write(self.runs / run_id / "brief.json", {})
        return run_id

    def test_only_runs_newer_than_the_newest_brief(self):
        matrix_runs = [
            "anvil-test-ci-261201-010000",
            self.brief("anvil-test-ci-261202-010000"),
            "anvil-test-ci-261204-010000",
        ]
        self.assertEqual(briefs.eligible(self.runs, matrix_runs), ["anvil-test-ci-261204-010000"])

    def test_orders_by_timestamp_and_caps_the_backlog(self):
        matrix_runs = [f"anvil-test-zz-2612{d:02d}-010000" for d in (1, 2, 3)]
        matrix_runs.append("anvil-test-aa-261204-010000")
        self.assertEqual(
            briefs.eligible(self.runs, matrix_runs),
            ["anvil-test-zz-261203-010000", "anvil-test-aa-261204-010000"],
        )


class SignalsTest(unittest.TestCase):
    def test_signals_replace_the_logs_in_the_analysis(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            signals = {"deployment_versions": {"galaxy_version": "26.2"}, "queuepool_timeout_count": 3}
            write(runs / "anvil-test-ci-261204-010000" / "signals.json", signals)
            analysis = {"runs": [{"run_id": "anvil-test-ci-261203-010000"},
                                 {"run_id": "anvil-test-ci-261204-010000"}]}
            runs_out = briefs.with_signals(analysis, runs)["runs"]
            self.assertEqual(runs_out[0], {"run_id": "anvil-test-ci-261203-010000"})
            self.assertEqual(runs_out[1]["queuepool_timeout_count"], 3)
            self.assertEqual(runs_out[1]["deployment_versions"], {"galaxy_version": "26.2"})


if __name__ == "__main__":
    unittest.main()
