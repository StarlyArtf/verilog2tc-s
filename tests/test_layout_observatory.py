import unittest
from dataclasses import dataclass

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_layout_observatory import observe_layouts
from verilog2tc.tc_route import build_tc_comps
from verilog2tc.tc_structure import recognize


def chain_fixture():
    graph = TCNetlist("observatory_chain")
    a = graph.cc_input(1, "a")
    n = graph.not1(a)
    graph.cc_output(n, 1, "y")
    board = {
        "components": build_tc_comps(
            graph, {0: (0, 0), 1: (10, 0), 2: (20, 0)}
        ),
        "wires": [
            {"start": (3, 0), "end": (9, 0), "points": [(3, 0), (9, 0)],
             "color": 1, "comment": ""},
            {"start": (12, 0), "end": (17, 0), "points": [(12, 0), (17, 0)],
             "color": 1, "comment": ""},
        ],
    }
    return graph, board


@dataclass
class FakeStage:
    board: dict


class LayoutObservatoryTests(unittest.TestCase):
    def test_four_variants_share_one_topology_initial_board(self):
        graph, board = chain_fixture()
        recognition = recognize(graph)
        compile_calls = []
        post_calls = []

        def compile_fake(graph_arg, layout, config, debug):
            compile_calls.append(layout)
            debug["recognition"] = recognition
            debug["metrics"] = {}
            debug["logical_board"] = board
            debug["board"] = board
            debug["trace"] = {"topology": {
                "strategy": "adaptive-connectivity",
                "final_route_mode": "maze",
                "used_semantic_floorplan": False,
                "planned_skeletons": {},
                "skeletons": {},
                "skeleton_events": [],
            }} if layout == "topology" else {}
            debug["topology"] = debug["trace"].get("topology", {})
            selected = "topology-adaptive" if layout == "topology" else "semantic-wide"
            return b"", {
                "layout": selected, "width": 25, "height": 5, "area": 125,
            }, debug

        def post_fake(graph_arg, recognition_arg, stage, config):
            post_calls.append(stage.board is board)
            return {
                "before": FakeStage(board),
                "sink_driven": FakeStage(board),
                "fork_join_folding": FakeStage(board),
                "local_reordering": FakeStage(board),
                "two_dimensional_compaction": FakeStage(board),
            }, {}

        observed = observe_layouts(
            graph, LayoutConfig(), compiler=compile_fake, postprocessor=post_fake,
            stage_builder=lambda *args: FakeStage(board),
        )

        self.assertEqual(compile_calls, ["semantic", "topology"])
        self.assertEqual(post_calls, [True])
        self.assertEqual(set(observed["variants"]), {
            "semantic", "topology", "topology_local", "topology_2d",
        })
        self.assertTrue(observed["variants"]["topology"]["independent"])
        self.assertEqual(
            observed["variants"]["topology_local"]["postprocessing_history"],
            ["sink_driven", "fork_join_folding", "local_reordering"],
        )
        self.assertEqual(
            observed["variants"]["topology_2d"]["postprocessing_history"][-1],
            "two_dimensional_compaction",
        )

    def test_whole_circuit_fallback_skips_independent_postprocessing(self):
        graph, board = chain_fixture()

        def compile_fake(graph_arg, layout, config, debug):
            debug["recognition"] = recognize(graph)
            debug["logical_board"] = board
            debug["trace"] = {}
            debug["topology"] = {}
            debug["metrics"] = {}
            selected = "constructive-beam" if layout == "topology" else "semantic-wide"
            return b"", {"layout": selected, "width": 25, "height": 5, "area": 125}, debug

        def post_fail(*args):
            raise AssertionError("postprocessing must not run")

        observed = observe_layouts(
            graph, LayoutConfig(), compiler=compile_fake, postprocessor=post_fail,
            stage_builder=lambda *args: FakeStage(board),
        )
        topology = observed["variants"]["topology"]
        local = observed["variants"]["topology_local"]
        two_dimensional = observed["variants"]["topology_2d"]

        self.assertTrue(topology["whole_circuit_fallback"])
        self.assertEqual(topology["topology_completion"], "whole_circuit_fallback")
        self.assertEqual(local["topology_completion"], "unavailable")
        self.assertEqual(two_dimensional["topology_completion"], "unavailable")

    def test_runtime_is_recorded_separately_and_cumulatively(self):
        graph, board = chain_fixture()

        def compile_fake(graph_arg, layout, config, debug):
            debug["recognition"] = recognize(graph)
            debug["logical_board"] = board
            debug["trace"] = {"topology": {
                "strategy": "adaptive-connectivity",
                "final_route_mode": "maze",
            }} if layout == "topology" else {}
            debug["topology"] = debug["trace"].get("topology", {})
            debug["metrics"] = {}
            selected = "topology-adaptive" if layout == "topology" else "semantic-wide"
            return b"", {"layout": selected, "width": 25, "height": 5, "area": 125}, debug

        def post_fake(graph_arg, recognition_arg, stage, config):
            return {
                "before": FakeStage(board),
                "sink_driven": FakeStage(board),
                "fork_join_folding": FakeStage(board),
                "local_reordering": FakeStage(board),
                "two_dimensional_compaction": FakeStage(board),
            }, {}

        observed = observe_layouts(
            graph, LayoutConfig(), compiler=compile_fake, postprocessor=post_fake,
            stage_builder=lambda *args: FakeStage(board),
        )

        for row in observed["variants"].values():
            self.assertIn("stage_seconds", row)
            self.assertIn("cumulative_seconds", row)
        self.assertGreaterEqual(
            observed["variants"]["topology_local"]["cumulative_seconds"],
            observed["variants"]["topology"]["cumulative_seconds"],
        )

    def test_compile_failure_is_encoded_as_unavailable_not_raised(self):
        graph, _ = chain_fixture()

        def compiler_fail(graph_arg, layout, config, debug):
            raise RuntimeError("no legal complete layout")

        observed = observe_layouts(graph, LayoutConfig(), compiler=compiler_fail)

        self.assertEqual(set(observed["variants"]), {
            "semantic", "topology", "topology_local", "topology_2d",
        })
        for variant in observed["variants"].values():
            self.assertIn("no legal complete layout", variant["unavailable"])


if __name__ == "__main__":
    unittest.main()
