"""The dashboards' instance list matches the instance configs."""

import json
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


if __name__ == "__main__":
    unittest.main()
