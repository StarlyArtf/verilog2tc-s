import unittest

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import build_tc_comps
from verilog2tc.tc_spacing_observation import (
    classify_layout_space,
    render_spacing_map,
)


def board_fixture():
    graph = TCNetlist("spacing_observation")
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
    spacing = {
        "decisions": [{
            "axis": 0,
            "boundary": 0,
            "minimum": 1,
            "preferred": 4,
            "actual": 4,
            "demand": 2,
            "reasons": ["signal:shared:0-1"],
            "related_nets": [0],
            "expansions": [{"amount": 3, "reason": "shared access"}],
            "contractions": [],
        }],
    }
    regions = {"logic:1": (-5, -3, 15, 3)}
    return graph, board, spacing, regions


class SpacingObservationTests(unittest.TestCase):
    def test_occupied_cells_have_overlap_priority_over_clearance(self):
        graph, board, spacing, regions = board_fixture()
        result = classify_layout_space(
            graph, board, spacing=spacing, regions=regions,
            bounds=(-8, -8, 40, 8),
        )

        self.assertIn((3, 0), result["classes"]["occupied"])
        self.assertNotIn((3, 0), result["classes"]["required_clearance"])

    def test_adjacent_cells_are_required_clearance(self):
        graph, board, spacing, regions = board_fixture()
        result = classify_layout_space(
            graph, board, spacing=spacing, regions=regions,
            bounds=(-8, -8, 40, 8),
        )

        self.assertIn((4, 1), result["classes"]["required_clearance"])

    def test_spacing_plan_extra_gap_is_temporary_reservation(self):
        graph, board, spacing, regions = board_fixture()
        result = classify_layout_space(
            graph, board, spacing=spacing, regions=regions,
            bounds=(-8, -8, 40, 8),
        )

        self.assertTrue(any(
            (x, y) in result["classes"]["temporary_reserved"]
            for x in range(5, 9)
            for y in (-2, 2)
        ))

    def test_region_space_and_far_empty_space_are_distinguished(self):
        graph, board, spacing, regions = board_fixture()
        result = classify_layout_space(
            graph, board, spacing=spacing, regions=regions,
            bounds=(-8, -8, 40, 8),
        )

        self.assertIn((7, -2), result["classes"]["unknown"])
        self.assertIn((35, 0), result["classes"]["invalid_empty"])

    def test_spacing_svg_preserves_classes_and_metadata(self):
        graph, board, spacing, regions = board_fixture()
        result = classify_layout_space(
            graph, board, spacing=spacing, regions=regions,
            bounds=(-8, -8, 40, 8),
        )
        svg = render_spacing_map(result)

        self.assertIn('viewBox="-8 -8 49 17"', svg)
        self.assertIn('data-space="temporary_reserved"', svg)
        self.assertIn("shared access", svg)


if __name__ == "__main__":
    unittest.main()
