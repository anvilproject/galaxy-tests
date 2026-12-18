"""Instance configs agree with the dashboards and workflows that read them.

An instance with `dashboards` is published; one without is test-only.
"""

import json
import re
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
TABS = {"raster", "results-brief", "deploy-stages", "costs"}


class InstancesTest(unittest.TestCase):
    def test_dashboard_list_matches_instance_configs(self):
        configs = {}
        for path in sorted((REPO / "instances").glob("*.yml")):
            config = yaml.safe_load(path.read_text())
            if "dashboards" in config:
                configs[config["name"]] = {k: config[k] for k in ("name", "label", "dashboards")}
        listed = json.loads((REPO / "docs/_data/instances.json").read_text())
        self.assertEqual({i["name"]: i for i in listed}, configs)
        self.assertEqual(listed[0]["name"], "anvil", "the default instance comes first")

    def test_tabs_and_brief_context(self):
        for instance in json.loads((REPO / "docs/_data/instances.json").read_text()):
            self.assertEqual(instance["dashboards"][0], "raster")
            self.assertLessEqual(set(instance["dashboards"]), TABS)
        for path in (REPO / "instances").glob("*.yml"):
            config = yaml.safe_load(path.read_text())
            if "dashboards" in config:
                self.assertTrue(config.get("brief_context"), path.name)

    def test_version_bump_covers_every_instance(self):
        workflows = REPO / ".github/workflows"
        bump = yaml.safe_load((workflows / "update-scheduled-tool-versions.yaml").read_text())
        matrix = bump["jobs"]["update-pinned-versions"]["strategy"]["matrix"]["instance"]
        every_instance = json.loads(re.search(r"'(\[.*?\])'", matrix).group(1))
        # PyYAML reads the workflow key `on` as the boolean True.
        choices = bump[True]["workflow_dispatch"]["inputs"]["instance"]["options"]
        configs = [yaml.safe_load(p.read_text()) for p in sorted((REPO / "instances").glob("*.yml"))]
        configs = [c for c in configs if "version_source" in c]
        names = sorted(c["name"] for c in configs)
        self.assertEqual(sorted(every_instance), names)
        self.assertEqual(sorted(choices), sorted(names + ["all"]))
        for config in configs:
            self.assertTrue((REPO / config["tool_list"]).is_file(), config["name"])
            self.assertIn(config["version_source"], ("bucket", "live"), config["name"])
            if config["version_source"] == "live":
                self.assertTrue(config.get("galaxy_url"), config["name"])
        nightly = (workflows / "anvil-nightly.yaml").read_text()
        anvil = next(c for c in configs if c["name"] == "anvil")
        self.assertIn(f"'{anvil['tool_list']}'", nightly,
                      "the nightly tests the list the bump keeps current")

    def test_hosted_instances_name_their_key_secret(self):
        for path in (REPO / "instances").glob("*.yml"):
            config = yaml.safe_load(path.read_text())
            self.assertEqual(config["name"], path.stem)
            if config.get("galaxy_url"):
                self.assertRegex(config.get("api_key_secret", ""), r"^[A-Z][A-Z0-9_]*$", path.name)
                self.assertTrue((REPO / config["tool_list"]).is_file(), path.name)
                self.assertTrue(config.get("test_client_ref"), path.name)
                self.assertRegex(config["name"], r"^[a-z0-9][a-z0-9-]*$", path.name)

    def test_time_limits_are_whole_seconds(self):
        for path in (REPO / "instances").glob("*.yml"):
            config = yaml.safe_load(path.read_text())
            # bool is an int in Python; `true` here would reach `timeout` as "true".
            for key, lowest in (("test_wait_seconds", 1), ("tool_timeout_seconds", 0),
                                ("test_budget_seconds", 0)):
                if key in config:
                    value = config[key]
                    self.assertIs(type(value), int, f"{path.name} {key}")
                    self.assertGreaterEqual(value, lowest, f"{path.name} {key}")
            # The action starts no tool with under 300 s of budget left.
            if config.get("test_budget_seconds"):
                self.assertGreater(config["test_budget_seconds"], 300, path.name)

    def test_hosted_budget_leaves_time_to_merge_and_upload(self):
        hosted = yaml.safe_load((REPO / ".github/workflows/_hosted-tool-tests.yaml").read_text())
        job_minutes = hosted["jobs"]["test"]["timeout-minutes"]
        for path in (REPO / "instances").glob("*.yml"):
            config = yaml.safe_load(path.read_text())
            if config.get("galaxy_url") and config.get("test_budget_seconds"):
                # Setup, purge and upload took ~7 minutes on CFDE (2026-12-17).
                self.assertLessEqual(config["test_budget_seconds"], (job_minutes - 15) * 60, path.name)


if __name__ == "__main__":
    unittest.main()
