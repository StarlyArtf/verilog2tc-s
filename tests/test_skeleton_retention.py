import unittest

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import build_tc_comps
from verilog2tc.tc_skeleton_retention import compare_skeleton_retention


def fixture():
    graph = TCNetlist("retention")
    a = graph.cc_input(1, "a")
    n = graph.not1(a)
    graph.cc_output(n, 1, "y")
    board = {
        "components": build_tc_comps(
            graph, {0: (0, 0), 1: (10, 0), 2: (20, 0)}
        ),
        "wires": [
            {
                "start": (3, 0), "end": (9, 0),
                "points": [(3, 0), (9, 0)], "color": 1, "comment": "",
            },
            {
                "start": (12, 0), "end": (17, 0),
                "points": [(12, 0), (17, 0)], "color": 1, "comment": "",
            },
        ],
    }
    planned = {
        "0": {
            "net": 0, "lane": 0, "start": 3, "end": 9,
            "vertical": False, "taps": [{"component": 0, "point": [3, 0]}],
        },
    }
    return graph, board, planned


class SkeletonRetentionTests(unittest.TestCase):
    def test_exact_trunk_and_consumer_access_are_directly_retained(self):
        graph, board, planned = fixture()
        final = {
            "0": {
                "trunk": [[3, 0], [9, 0]],
                "branches": [],
                "connected_pins": [[3, 0], [9, 0]],
                "access_points": [[3, 0], [9, 0]],
            },
        }
        result = compare_skeleton_retention(planned, final, graph, board)

        self.assertEqual(result["nets"]["0"]["status"], "direct_retained")
        self.assertEqual(result["nets"]["0"]["geometry_coverage"], 1.0)
        self.assertEqual(result["nets"]["0"]["consumer_access_retention"], 1.0)

    def test_translated_trunk_with_preserved_access_is_relocated_retained(self):
        graph, board, planned = fixture()
        final = {
            "0": {
                "trunk": [[4, 1], [10, 1]],
                "branches": [[[3, 0], [4, 1]], [[9, 0], [10, 1]]],
                "connected_pins": [[3, 0], [9, 0]],
                "access_points": [[3, 0], [4, 1], [9, 0], [10, 1]],
            },
        }
        result = compare_skeleton_retention(planned, final, graph, board)

        self.assertEqual(result["nets"]["0"]["status"], "relocated_retained")
        self.assertEqual(result["nets"]["0"]["translation"], [1, 1])

    def test_shortened_trunk_kept_through_branch_is_repaired_retained(self):
        graph, board, planned = fixture()
        final = {
            "0": {
                "trunk": [[5, 0], [9, 0]],
                "branches": [[[3, 0], [5, 0]]],
                "connected_pins": [[3, 0], [9, 0]],
                "access_points": [[3, 0], [5, 0], [9, 0]],
            },
        }
        result = compare_skeleton_retention(planned, final, graph, board)

        self.assertEqual(result["nets"]["0"]["status"], "repaired_retained")

    def test_missing_final_geometry_is_discarded(self):
        graph, board, planned = fixture()
        result = compare_skeleton_retention(planned, {}, graph, board)

        self.assertEqual(result["nets"]["0"]["status"], "discarded")
        self.assertEqual(result["nets"]["0"]["final_trunk_length"], 0)

    def test_similar_unseeded_shape_without_consumer_evidence_is_not_retained(self):
        graph, board, planned = fixture()
        final = {
            "0": {
                "trunk": [[3, 0], [9, 0]],
                "branches": [],
                "connected_pins": [],
                "access_points": [],
            },
        }
        result = compare_skeleton_retention(planned, final, graph, board)

        self.assertEqual(result["nets"]["0"]["status"], "discarded")
        self.assertEqual(result["nets"]["0"]["consumer_access_retention"], 0.0)

    def test_missing_planned_data_is_unavailable(self):
        graph, board, _ = fixture()
        result = compare_skeleton_retention({}, {}, graph, board)

        self.assertEqual(result["summary"]["status_counts"]["unavailable"], 0)
        self.assertEqual(result["summary"]["overall_status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
