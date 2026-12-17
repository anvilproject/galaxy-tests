"""Each selection mode picks the tools the run's inputs ask for."""

import random
import tempfile
import unittest
from pathlib import Path

import anvil_select_tool_ids as selector

TESTABLE = [
    "cat1",
    "toolshed/repos/iuc/fastp/fastp/1.0",
    "toolshed/repos/iuc/data_manager_x/dm/1.0",
    "toolshed/repos/devteam/emboss_5/EMBOSS: compseq14/5.0.0",
    "toolshed/repos/iuc/bwa/bwa_mem/0.7",
]


def choose(testable=TESTABLE, list_file="", random_count=0, page_size=0, page_number=0):
    return selector.select(testable, list_file, random_count, page_size, page_number,
                           ["data_manager"], random.Random(1))[0]


class SelectTest(unittest.TestCase):
    def test_list_file_keeps_ids_with_spaces_and_drops_comments(self):
        with tempfile.TemporaryDirectory() as directory:
            pinned = Path(directory) / "pinned.txt"
            pinned.write_text("# paused\n  # tools/busco/1.0\n\n \t\ntools/EMBOSS: compseq14/1.0\ntools/active/1.0\n")
            self.assertEqual(choose(list_file=str(pinned), random_count=2, page_size=1),
                             ["tools/EMBOSS: compseq14/1.0", "tools/active/1.0"])

    def test_list_file_works_without_tests_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            pinned = Path(directory) / "pinned.txt"
            pinned.write_text("cat1\n")
            self.assertEqual(choose(testable=[], list_file=str(pinned)), ["cat1"])

    def test_missing_or_empty_list_file_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            empty = Path(directory) / "empty.txt"
            empty.write_text("# nothing\n")
            for path in (str(empty), str(Path(directory) / "absent.txt")):
                with self.assertRaises(ValueError):
                    choose(list_file=path)

    def test_random_sample_skips_excluded_tools(self):
        sample = choose(random_count=10)
        self.assertEqual(sorted(sample), sorted(i for i in TESTABLE if "data_manager" not in i))
        self.assertEqual(len(choose(random_count=2)), 2)

    def test_page_follows_server_order_and_fails_past_the_end(self):
        self.assertEqual(choose(page_size=2, page_number=1), TESTABLE[2:4])
        self.assertEqual(choose(page_size=2, page_number=2), TESTABLE[4:])
        for page_number in (3, -1):
            with self.assertRaises(ValueError):
                choose(page_size=2, page_number=page_number)

    def test_random_sample_fails_when_everything_is_excluded(self):
        with self.assertRaises(ValueError):
            choose(testable=["toolshed/repos/x/data_manager_y/dm/1"], random_count=3)

    def test_default_is_every_testable_tool(self):
        self.assertEqual(choose(), TESTABLE)

    def test_modes_other_than_a_list_need_tests_summary(self):
        for kwargs in ({}, {"random_count": 2}, {"page_size": 2}):
            with self.assertRaises(ValueError):
                choose(testable=[], **kwargs)


if __name__ == "__main__":
    unittest.main()
