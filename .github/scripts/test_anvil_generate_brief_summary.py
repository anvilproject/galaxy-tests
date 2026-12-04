"""Check summary retention and deployment version fact building without calling the Gemini API."""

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
                facts_unchanged = brief.build_facts(analysis, "run-2", 4)
                self.assertEqual(
                    facts_unchanged["deployment_versions"],
                    {"galaxy_version": "26.1", "k8s_version": "v1.36.2+rke2r1"},
                )
                self.assertEqual(facts_unchanged["deployment_version_changes"], {})

                facts_changed = brief.build_facts(analysis, "run-3", 4)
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

