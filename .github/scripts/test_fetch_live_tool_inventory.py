"""Which installed tool ids count as versions of a pin."""

import unittest

from fetch_live_tool_inventory import candidates

INSTALLED = [
    "cat1",
    "toolshed.g2.bx.psu.edu/repos/iuc/datamash_ops/datamash_ops/1.9+galaxy0",
    "toolshed.g2.bx.psu.edu/repos/iuc/datamash_ops/datamash_ops/1.9+galaxy1",
    "toolshed.g2.bx.psu.edu/repos/iuc/datamash_ops/datamash_ops_extra/1.0",
    "toolshed.g2.bx.psu.edu/repos/other/datamash_ops/datamash_ops/2.0",
]


class CandidatesTest(unittest.TestCase):
    def test_the_pin_and_newer_versions_of_the_same_tool(self):
        pin = "toolshed.g2.bx.psu.edu/repos/iuc/datamash_ops/datamash_ops/1.9+galaxy0"
        self.assertEqual(candidates(pin, INSTALLED), INSTALLED[1:3])

    def test_older_versions_are_left_out(self):
        pin = "toolshed.g2.bx.psu.edu/repos/iuc/datamash_ops/datamash_ops/1.9+galaxy1"
        self.assertEqual(candidates(pin, INSTALLED), INSTALLED[2:3])

    def test_unorderable_versions_are_all_kept(self):
        installed = ["t/repos/o/r/x/17-b804f", "t/repos/o/r/x/18-8cc5c+galaxy0"]
        self.assertEqual(candidates("t/repos/o/r/x/18-8cc5c+galaxy0", installed), installed)

    def test_builtin_is_only_itself(self):
        self.assertEqual(candidates("cat1", INSTALLED), ["cat1"])
        self.assertEqual(candidates("Grep1", INSTALLED), [])

    def test_uninstalled_tool_has_none(self):
        self.assertEqual(candidates("toolshed.g2.bx.psu.edu/repos/iuc/gone/gone/1.0", INSTALLED), [])


if __name__ == "__main__":
    unittest.main()
