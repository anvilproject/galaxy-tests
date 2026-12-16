"""The dashboards' instance list matches the instance configs."""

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
            configs[config["name"]] = {k: config[k] for k in ("name", "label", "dashboards")}
        listed = json.loads((REPO / "docs/_data/instances.json").read_text())
        self.assertEqual({i["name"]: i for i in listed}, configs)
        self.assertEqual(listed[0]["name"], "anvil", "the default instance comes first")

    def test_tabs_and_brief_context(self):
        for instance in json.loads((REPO / "docs/_data/instances.json").read_text()):
            self.assertEqual(instance["dashboards"][0], "raster")
            self.assertLessEqual(set(instance["dashboards"]), TABS)
        for path in (REPO / "instances").glob("*.yml"):
            self.assertTrue(yaml.safe_load(path.read_text()).get("brief_context"), path.name)

    def test_version_bump_covers_every_instance(self):
        workflows = REPO / ".github/workflows"
        bump = yaml.safe_load((workflows / "update-scheduled-tool-versions.yaml").read_text())
        matrix = bump["jobs"]["update-pinned-versions"]["strategy"]["matrix"]["instance"]
        every_instance = json.loads(re.search(r"'(\[.*?\])'", matrix).group(1))
        # PyYAML reads the workflow key `on` as the boolean True.
        choices = bump[True]["workflow_dispatch"]["inputs"]["instance"]["options"]
        configs = [yaml.safe_load(p.read_text()) for p in sorted((REPO / "instances").glob("*.yml"))]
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


if __name__ == "__main__":
    unittest.main()
