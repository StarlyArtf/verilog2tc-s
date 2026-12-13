import unittest

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_quality import (
    measure_local_directness,
    measure_physical_layout,
    measure_shared_organization,
)
from verilog2tc.tc_route import build_tc_comps


def wire(start, end, color=1):
    return {
        "start": start,
        "end": end,
        "points": [start, end],
        "color": color,
        "comment": "",
    }


def straight_chain():
    graph = TCNetlist("quality_chain")
    a = graph.cc_input(1, "a")
    n = graph.not1(a)
    graph.cc_output(n, 1, "y")
    components = build_tc_comps(graph, {0: (0, 0), 1: (10, 0), 2: (20, 0)})
    board = {
        "components": components,
        "wires": [wire((3, 0), (9, 0)), wire((12, 0), (17, 0))],
    }
    return graph, board


def shared_fanout():
    graph = TCNetlist("quality_fanout")
    source = graph.cc_input(1, "source")
    for index, y in enumerate((-8, 0, 8)):
        graph.cc_output(source, 1, f"y{index}")
    components = build_tc_comps(graph, {
        0: (0, 0),
        1: (20, -8),
        2: (20, 0),
        3: (20, 8),
    })
    board = {
        "components": components,
        "wires": [
            wire((3, 0), (16, 0)),
            wire((16, -8), (16, 0)),
            wire((16, 0), (16, 8)),
            wire((16, -8), (17, -8)),
            wire((16, 0), (17, 0)),
            wire((16, 8), (17, 8)),
        ],
    }
    return graph, board


class PhysicalLayoutMetricsTests(unittest.TestCase):
    def test_known_chain_geometry_uses_explicit_area_definitions(self):
        graph, board = straight_chain()
        metrics = measure_physical_layout(graph, board)

        self.assertEqual(metrics["component_bbox_area"], 125)
        self.assertEqual(metrics["core_component_bbox_area"], 12)
        self.assertEqual(metrics["full_circuit_bbox_area"], 125)
        self.assertEqual(metrics["component_body_area"], 56)
        self.assertEqual(metrics["pin_occupied_area"], 4)
        self.assertEqual(metrics["physical_wire_occupied_area"], 13)
        self.assertEqual(metrics["total_occupied_area"], 69)
        self.assertEqual(metrics["physical_wire_length"], 11)
        self.assertEqual(metrics["wire_turns"], 0)
        self.assertEqual(metrics["connection_junctions"], 0)
        self.assertEqual(metrics["nonconnected_crossings"], 0)
        self.assertTrue(metrics["definitions"]["ports_included"])

    def test_multiterminal_net_is_excluded_from_directness_denominator(self):
        graph, board = shared_fanout()
        metrics = measure_physical_layout(graph, board)
        directness = measure_local_directness(graph, board)

        self.assertGreater(metrics["physical_wire_length"], 0)
        self.assertEqual(directness["two_terminal_net_count"], 0)
        self.assertIsNone(directness["two_terminal_no_turn_ratio"])
        self.assertEqual(
            directness["unavailable"]["two_terminal_no_turn_ratio"],
            "no two-terminal physical nets",
        )

    def test_shared_trunk_and_branches_are_distinguished(self):
        graph, board = shared_fanout()
        shared = measure_shared_organization(graph, board)

        self.assertEqual(shared["shared_net_count"], 1)
        self.assertGreater(shared["trunk_length"], 0)
        self.assertGreater(shared["branch_length"], 0)
        self.assertGreater(shared["branch_access_average"], 0)
        self.assertIsNotNone(shared["trunk_orientation_consistency"])

    def test_missing_geometry_is_null_not_zero(self):
        graph = TCNetlist("empty_quality")
        metrics = measure_physical_layout(graph, {"components": [], "wires": []})

        self.assertIsNone(metrics["component_bbox_area"])
        self.assertIsNone(metrics["full_circuit_bbox_area"])
        self.assertEqual(
            metrics["unavailable"]["full_circuit_bbox_area"],
            "no physical geometry",
        )


if __name__ == "__main__":
    unittest.main()
