import unittest

from scripts.wildclawbench.frozen_web_references import EvidenceGap
from scripts.wildclawbench.frozen_web_references_graph import shortest_paths


class ShortestPathsTest(unittest.TestCase):
    def test_all_equal_paths_and_longer_path_excluded(self):
        paths, _, _ = shortest_paths([
            ["A", "C", "D"], ["C", "Z"], ["D", "Z"],
            ["A", "E"], ["E", "F"], ["F", "Z"],
        ], "A", "Z")
        self.assertEqual(paths, [["A", "C", "Z"], ["A", "D", "Z"]])

    def test_no_invented_edge_between_disconnected_papers(self):
        with self.assertRaises(EvidenceGap):
            shortest_paths([["A", "C"], ["D", "Z"]], "A", "Z")


if __name__ == "__main__":
    unittest.main()
