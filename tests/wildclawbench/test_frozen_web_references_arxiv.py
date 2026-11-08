"""Caption checks cover the alphabetic supplementary labels in frozen PDFs."""
import unittest
import re

from scripts.wildclawbench.frozen_web_references_arxiv import caption_inventory, heading_pattern, literal_pattern


class CaptionInventoryTest(unittest.TestCase):
    def test_distinct_labels_and_appendix_boundary(self):
        inventory = caption_inventory([
            "Figure 1: Main plot\nTable 1. Main result\nSee Table 2 in the text.\n",
            "Figure 1: Repeated caption\nTable 2: Another result\n",
            "Supplementary Material\nFigure D: Extra plot\nTable I: First result\nTable S: Last result\n",
            "Table S: A repeated reference\nFigure D. Repeated label\n",
        ], 3)
        self.assertEqual(inventory["main"], {"figures": {"1": 1}, "tables": {"1": 1, "2": 2}})
        self.assertEqual(inventory["appendix"], {"figures": {"D": 3}, "tables": {"I": 3, "S": 3}})

    def test_appendix_mention_does_not_create_appendix(self):
        inventory = caption_inventory(["See Appendix A.\nFigure 1: Main\nTable 1: Main\n"], None)
        self.assertEqual(inventory["appendix"], {"figures": {}, "tables": {}})
        self.assertEqual(inventory["main"]["figures"], {"1": 1})

    def test_literal_names_escape_punctuation_and_accept_whitespace(self):
        pattern = literal_pattern("A. B (Example)")
        self.assertIsNotNone(re.fullmatch(pattern, "A.  B (Example)"))
        self.assertIsNone(re.fullmatch(pattern, "Ax B Example"))

    def test_heading_number_punctuation_does_not_change_section(self):
        pattern = heading_pattern("A. GTR Generation")
        self.assertIsNotNone(re.fullmatch(pattern, "A GTR Generation"))
        self.assertIsNotNone(re.fullmatch(pattern, "A. GTR Generation"))


if __name__ == "__main__":
    unittest.main()
