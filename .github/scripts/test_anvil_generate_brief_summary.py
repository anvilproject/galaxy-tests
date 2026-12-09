"""Check fact building, tiering and summary retention without calling the Gemini API."""

import gzip
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock


spec = importlib.util.spec_from_file_location(
    "brief", Path(__file__).with_name("anvil_generate_brief_summary.py")
)
brief = importlib.util.module_from_spec(spec)
spec.loader.exec_module(brief)


class SummaryRetentionTest(unittest.TestCase):
    def test_legacy_migration_and_per_run_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "brief-summary.json"
            old = {"run_id": "old", "model": "old-model", "summary": "Original text"}
            new = {"run_id": "new", "model": brief.MODEL_DEFAULT, "summary": "New text"}
            path.write_text(json.dumps(old))
            brief.save_summary(str(path), new)
            self.assertEqual(json.loads(path.read_text())["summaries"], {"old": old, "new": new})
            revised = dict(new, summary="Revised text")
            brief.save_summary(str(path), revised)
            self.assertEqual(json.loads(path.read_text())["summaries"], {"old": old, "new": revised})

    def test_first_summary_creates_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "brief-summary.json"
            summary = {"run_id": "first", "summary": "First text"}
            brief.save_summary(str(path), summary)
            self.assertEqual(json.loads(path.read_text()), {"summaries": {"first": summary}})


class DeploymentVersionFactsTest(unittest.TestCase):
    def test_extract_versions_and_detect_changes_in_build_facts(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deployments_dir = tmp_path / "deployments"
            tool_tests_dir = tmp_path / "tool-tests"

            for run_id, gx_ver, k8s_ver, chart_ver in [
                ("run-1", "26.1", "v1.36.2+rke2r1", "(role default)"),
                ("run-2", "26.1", "v1.36.2+rke2r1", "(role default)"),
                ("run-3", "26.2", "v1.36.2+rke2r1", "6.5.0"),
            ]:
                d_dir = deployments_dir / run_id
                t_dir = tool_tests_dir / run_id
                d_dir.mkdir(parents=True)
                t_dir.mkdir(parents=True)
                (t_dir / "results.json").write_text(
                    json.dumps({"tests": [{"data": {"job": {"galaxy_version": gx_ver}}}]})
                )
                with gzip.open(d_dir / "ingress-nginx.log.gz", "wt") as f:
                    f.write(
                        f'I1016 11:30:12.016867 7 main.go:248] "Running in Kubernetes cluster" '
                        f'major="1" minor="36" git="{k8s_ver}" state="clean"\n'
                    )
                (d_dir / "ansible-output.log").write_text(
                    f'ok: [localhost] => {{\n    "msg": [\n        "Galaxy Chart Version: {chart_ver}"\n    ]\n}}\n'
                )

            analysis = {
                "runs": [
                    {"run_id": "run-1", "counts": {"new": 0, "continuing": 0, "recovered": 0}},
                    {"run_id": "run-2", "counts": {"new": 0, "continuing": 0, "recovered": 0}},
                    {"run_id": "run-3", "counts": {"new": 1, "continuing": 0, "recovered": 0}},
                ]
            }

            with (
                mock.patch.object(brief, "DEPLOYMENTS_DIR", str(deployments_dir)),
                mock.patch.object(brief, "TOOL_TESTS_DIR", str(tool_tests_dir)),
            ):
                facts_unchanged = brief.build_facts(analysis, "run-2")
                self.assertEqual(
                    facts_unchanged["deployment_versions"],
                    {"galaxy_version": "26.1", "k8s_version": "v1.36.2+rke2r1"},
                )
                self.assertEqual(facts_unchanged["deployment_version_changes"], {})

                facts_changed = brief.build_facts(analysis, "run-3")
                self.assertEqual(
                    facts_changed["deployment_versions"],
                    {
                        "galaxy_version": "26.2",
                        "k8s_version": "v1.36.2+rke2r1",
                        "galaxy_chart_version": "6.5.0",
                    },
                )
                self.assertEqual(
                    facts_changed["deployment_version_changes"],
                    {
                        "galaxy_version": {
                            "previous": "26.1",
                            "current": "26.2",
                            "previous_run_id": "run-2",
                        }
                    },
                )


class ToolVersionChangeFactsTest(unittest.TestCase):
    @staticmethod
    def cell(versions, failed=0, attempted=3):
        return {"versions": versions, "tests_failed": failed, "tests_errored": 0, "tests_attempted": attempted}

    def test_reports_only_failures_that_arrived_with_a_new_version(self):
        cell = self.cell
        matrix = {
            "runs": ["r1", "r2", "r3"],
            "cells": {
                "repos/x/updated_now_failing": {"r1": cell(["1"]), "r3": cell(["2"], failed=3)},
                "repos/x/same_version_failing": {"r2": cell(["1"]), "r3": cell(["1"], failed=1)},
                "repos/x/already_failing": {"r2": cell(["1"], failed=1), "r3": cell(["2"], failed=1)},
                "repos/x/updated_passing": {"r2": cell(["1"]), "r3": cell(["2"])},
                "repos/x/first_tested": {"r3": cell(["1"], failed=2)},
            },
        }
        self.assertEqual(
            brief.compute_tool_version_changes(matrix, "r3"),
            [
                {
                    "tool": "updated_now_failing",
                    "previous_versions": ["1"],
                    "current_versions": ["2"],
                    "previous_run_id": "r1",
                    "tests_failed_or_errored": 3,
                    "tests_attempted": 3,
                }
            ],
        )

    def test_missing_matrix_or_run_yields_nothing(self):
        self.assertEqual(brief.compute_tool_version_changes(None, "r1"), [])
        self.assertEqual(brief.compute_tool_version_changes({"runs": [], "cells": {}}, "r1"), [])


def cell(versions, failed=0, attempted=3):
    return {"versions": versions, "tests_failed": failed, "tests_errored": 0, "tests_attempted": attempted}


class ToolTiersTest(unittest.TestCase):
    RUNS = ["r1-260101-000000", "r2-260102-000000", "r3-260103-000000", "r4-260104-000000"]

    def tiers(self, cells, known_issues=None):
        matrix = {"runs": self.RUNS, "cells": cells}
        with tempfile.TemporaryDirectory() as tmp:
            return brief.tool_tiers(
                matrix, self.RUNS[-1], details_dir=tmp, tool_tests_dir=tmp, inventory_path=tmp, known_issues=known_issues
            )

    def test_streak_length_decides_the_tier(self):
        r1, r2, r3, r4 = self.RUNS
        tiers = self.tiers(
            {
                "repos/x/one_bad_day": {r3: cell(["1"]), r4: cell(["1"], failed=1)},
                "repos/x/two_in_a_row": {r2: cell(["1"]), r3: cell(["1"], failed=1), r4: cell(["1"], failed=1)},
                "repos/x/untested_run_does_not_break_streak": {
                    r1: cell(["1"]),
                    r2: cell(["1"], failed=1),
                    r4: cell(["1"], failed=1),
                },
                "repos/x/recovered": {r2: cell(["1"], failed=1), r3: cell(["1"], failed=1), r4: cell(["1"])},
                "repos/x/blip_recovered": {r3: cell(["1"], failed=1), r4: cell(["1"])},
            }
        )
        self.assertEqual([t["tool"] for t in tiers["first_failures"]], ["one_bad_day"])
        self.assertEqual(
            [t["tool"] for t in tiers["investigate"]], ["two_in_a_row", "untested_run_does_not_break_streak"]
        )
        self.assertEqual(tiers["recovered_after_streak"], [{"tool": "recovered", "failed_runs_before_recovery": 2}])

    def test_streak_past_the_window_is_long_standing(self):
        runs = [f"r{i}-2601{i:02d}-000000" for i in range(1, 10)]
        cells = {"repos/x/old": {r: cell(["1"], failed=1) for r in runs}}
        with tempfile.TemporaryDirectory() as tmp:
            tiers = brief.tool_tiers({"runs": runs, "cells": cells}, runs[-1], tmp, tmp, tmp)
        self.assertEqual(tiers["long_standing"], [{"tool": "old", "consecutive_failing_runs": 9}])

    def test_known_issues_are_cited_not_investigated(self):
        r1, r2, r3, r4 = self.RUNS
        known = {"tracked_tool": {"link": "L", "note": "N"}, "fixed_tool": {"link": "L2", "note": "N2"}}
        tiers = self.tiers(
            {
                "repos/x/tracked_tool": {r3: cell(["1"], failed=1), r4: cell(["1"], failed=1)},
                "repos/x/fixed_tool": {r3: cell(["1"], failed=1), r4: cell(["1"])},
            },
            known,
        )
        self.assertEqual(tiers["investigate"], [])
        self.assertEqual(
            tiers["tracked"], [{"tool": "tracked_tool", "consecutive_failing_runs": 2, "link": "L", "note": "N"}]
        )
        self.assertEqual(tiers["known_issues_now_passing"], ["fixed_tool"])


class JobEvidenceTest(unittest.TestCase):
    TOOL = "toolshed.g2.bx.psu.edu/repos/x/tool/tool"

    def write_run(self, root, run_id, version, job):
        directory = Path(root) / run_id
        directory.mkdir(parents=True)
        test = {"data": {"tool_id": self.TOOL, "tool_version": version, "test_index": 0, "job": job}}
        (directory / "results.json").write_text(json.dumps({"tests": [test]}))

    def test_error_line_already_present_at_last_pass_is_separated_from_new_ones(self):
        traceback = "OSError: [Errno 16] Device or resource busy: '/galaxy/server/database/jobs/{}/tmp'"
        with tempfile.TemporaryDirectory() as tmp:
            self.write_run(
                tmp,
                "pass-260101-000000",
                "1.0",
                {"state": "ok", "exit_code": 0, "tool_stderr": "[2026-01-01 01:00:00] " + traceback.format(1)},
            )
            self.write_run(
                tmp,
                "fail-260102-000000",
                "2.0",
                {
                    "state": "error",
                    "exit_code": 0,
                    "job_messages": [{"type": "regex", "stream": "stderr", "match": "Error:"}],
                    "tool_stderr": "[2026-01-02 02:00:00] " + traceback.format(2) + "\nfatal: new problem",
                },
            )
            evidence = brief.job_evidence(
                self.TOOL,
                {"version": "2.0", "test_index": 0},
                "fail-260102-000000",
                "pass-260101-000000",
                brief.ResultsCache(tmp),
            )
        self.assertEqual(evidence["why_galaxy_failed_the_job"], ["regex on stderr: 'Error:'"])
        last_pass = evidence["last_pass_job"]
        self.assertEqual(last_pass["version"], "1.0")
        self.assertEqual(last_pass["why_galaxy_failed_the_job"], [])
        self.assertEqual(last_pass["stderr_error_lines_also_present_then"], ["OSError: [Errno 16] Device or resource busy: '<path>"])
        self.assertEqual(last_pass["stderr_error_lines_new_now"], ["fatal: new problem"])

    def test_test_without_a_job_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write_run(tmp, "fail-260102-000000", "2.0", {})
            evidence = brief.job_evidence(
                self.TOOL, {"version": "2.0", "test_index": 0}, "fail-260102-000000", None, brief.ResultsCache(tmp)
            )
        self.assertIn("before a job was created", evidence["job"])


class KnownIssuesTest(unittest.TestCase):
    def test_entries_without_link_or_with_long_note_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "known.yml"
            path.write_text(
                "good:\n  link: https://example.org/1\n  note: short\n"
                "no_link:\n  note: short\n"
                f"long_note:\n  link: https://example.org/2\n  note: {'x' * 200}\n"
            )
            with mock.patch("sys.stderr"):
                known = brief.load_known_issues(str(path))
        self.assertEqual(known, {"good": {"link": "https://example.org/1", "note": "short"}})

    def test_missing_file_means_no_known_issues(self):
        self.assertEqual(brief.load_known_issues(""), {})
        self.assertEqual(brief.load_known_issues("/nonexistent/known.yml"), {})


class ResponseSchemaTest(unittest.TestCase):
    def test_tools_limited_to_investigated_ones(self):
        schema = brief.response_schema({"investigate": [{"tool": "a"}, {"tool": "b"}]})
        tools = schema["properties"]["tools"]
        self.assertEqual(tools["maxItems"], 2)
        self.assertEqual(tools["items"]["properties"]["tool"]["enum"], ["a", "b"])
        self.assertEqual(
            tools["items"]["required"], ["tool", "assessment", "headline", "diagnosis", "next_step"]
        )


class GeminiTextExtractionTest(unittest.TestCase):
    def test_extract_gemini_text_skips_thought_parts(self):
        response = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"thought": True, "text": "Let's check if I need the second paragraph."},
                            {"text": "Final prose summary paragraph."},
                        ]
                    }
                }
            ]
        }
        self.assertEqual(brief.extract_gemini_text(response), "Final prose summary paragraph.")

    def test_sanitize_summary_text_strips_leaked_inline_thought_and_duplicate_draft(self):
        corrupted = (
            "New tool execution errors appeared in salmon (3 tests).}"
            "[Wait — let's check if I need the second paragraph. The prompt says: "
            '"Only write this second paragraph when the evidence actually points somewhat one way."]\n\n'
            "Let's re-read the prompt on the second paragraph carefully.\n\n"
            "New tool execution errors appeared this run in salmon (3 tests).\n\n"
            "For the new salmon error, this exact signature was recorded for the first time."
        )
        self.assertEqual(
            brief.sanitize_summary_text(corrupted),
            "New tool execution errors appeared in salmon (3 tests).",
        )


if __name__ == "__main__":
    unittest.main()

