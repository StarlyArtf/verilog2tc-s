import unittest
from unittest.mock import patch

from tools.benchmark_topology_builtins import full_adder, register_bank
from verilog2tc.tc_channels import route_channels
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_local_portfolio import (
    LocalUpdate,
    apply_local_portfolio,
    route_local_update,
)
from verilog2tc.tc_route import Candidate, build_tc_comps, route_and_emit
from verilog2tc.tc_strategy import search_plan
from verilog2tc.tc_structure import recognize


def two_branches():
    graph = TCNetlist()
    for index in range(2):
        value = graph.cc_input(8, f"in{index}")
        graph.cc_output(graph.neg(value, 8), 8, f"out{index}")
    recognition = recognize(graph)
    config = LayoutConfig()
    trace = {}
    positions, wires = route_channels(
        graph, columns=[[0, 3], [1, 4], [2, 5]],
        config=config, net_info=recognition.nets, trace=trace,
    )
    board = {
        "components": build_tc_comps(graph, positions),
        "wires": wires,
    }
    return graph, recognition, config, Candidate(
        "base", positions, board, {}, trace, 1.0,
    )


def mixed_graph():
    graph = register_bank()
    a, b, c = (graph.cc_input(8, key) for key in "abc")
    value = graph.add(a, b, 8)
    for _ in range(5):
        value = graph.neg(value, 8)
    graph.cc_output(value, 8, "chain_result")
    graph.cc_output(
        graph.add(graph.xorw(a, c, 8), graph.andw(b, c, 8), 8),
        8, "sum",
    )
    shared = graph.orw(a, b, 8)
    graph.cc_output(graph.neg(shared, 8), 8, "negative")
    graph.cc_output(graph.notw(shared, 8), 8, "inverted")
    return graph


class LocalPortfolioTests(unittest.TestCase):
    def test_transaction_changes_only_affected_net_wires(self):
        graph, recognition, config, base = two_branches()
        positions = dict(base.positions)
        positions[1] = positions[1][0] + 1, positions[1][1]
        rotations = {node: 0 for node in positions}
        remaining = [24000]
        wires, record = route_local_update(
            graph, recognition, config, base.positions,
            {node: 0 for node in base.positions},
            positions, rotations, base.circuit["wires"],
            remaining=remaining,
        )

        self.assertIsNotNone(wires)
        self.assertEqual(record["affected_nets"], [0, 1])
        self.assertEqual(record["frozen_nets"], [3, 4])
        for net in (3, 4):
            self.assertEqual(
                [wire for wire in wires if wire["net_id"] == net],
                [wire for wire in base.circuit["wires"] if wire["net_id"] == net],
            )

    def test_failed_local_route_keeps_the_backbone_untouched(self):
        graph, recognition, config, base = two_branches()
        proposal = LocalUpdate(
            "translation:test", "translation", "single:1",
            ((1, (base.positions[1][0] + 1, base.positions[1][1]), 0),),
            "test", ("pattern", "translation"),
        )
        with patch(
            "verilog2tc.tc_local_portfolio._pattern_updates",
            return_value=[],
        ), patch(
            "verilog2tc.tc_local_portfolio._translation_updates",
            return_value=[],
        ), patch(
            "verilog2tc.tc_local_portfolio._affinity_updates",
            return_value=[],
        ), patch(
            "verilog2tc.tc_local_portfolio._joint_candidates",
            return_value=[proposal],
        ), patch(
            "verilog2tc.tc_local_portfolio.route_local_update",
            return_value=(None, {"code": "LOCAL_ROUTE_FAILED"}),
        ):
            result, trace = apply_local_portfolio(
                graph, recognition, config, base,
                lambda *args, **kwargs: self.fail("rejected route was evaluated"),
            )

        self.assertIs(result, base)
        self.assertEqual(trace["local_fallbacks"], 1)
        self.assertEqual(trace["whole_circuit_fallbacks"], 0)
        self.assertTrue(trace["attempts"][0]["rolled_back"])

    def test_successful_local_transaction_is_committed_as_one_update(self):
        graph, recognition, config, base = two_branches()
        target = (base.positions[1][0] + 1, base.positions[1][1])
        proposal = LocalUpdate(
            "translation:test", "translation", "single:1",
            ((1, target, 0),),
            "test", ("pattern", "translation"),
        )

        def assess(name, positions, wires, trace, seconds, *, rotations=None):
            return Candidate(
                name, positions,
                {"components": build_tc_comps(
                    graph, positions, rotations=rotations,
                ), "wires": wires},
                {}, trace, 0.9,
            )

        with patch(
            "verilog2tc.tc_local_portfolio._pattern_updates",
            return_value=[],
        ), patch(
            "verilog2tc.tc_local_portfolio._translation_updates",
            return_value=[],
        ), patch(
            "verilog2tc.tc_local_portfolio._affinity_updates",
            return_value=[],
        ), patch(
            "verilog2tc.tc_local_portfolio._joint_candidates",
            return_value=[proposal],
        ):
            result, trace = apply_local_portfolio(
                graph, recognition, config, base, assess,
            )

        self.assertEqual(result.positions[1], target)
        self.assertEqual(result.positions[0], base.positions[0])
        self.assertEqual(trace["selected"], result.name)
        self.assertTrue(trace["attempts"][0]["accepted"])
        self.assertFalse(trace["attempts"][0]["rolled_back"])

    def test_mixed_pcl_keeps_single_backend_and_runs_local_portfolio(self):
        graph = mixed_graph()
        recognition = recognize(graph)
        plan = search_plan(
            graph, recognition, LayoutConfig(), "pcl", "adaptive",
        )
        self.assertEqual(plan.engines, ("pcl",))

        _, stats = route_and_emit(
            graph, config=LayoutConfig(), verbose=False,
        )
        self.assertFalse(stats["search"]["whole_circuit_fallback"])
        self.assertIn("local_portfolio", stats)
        trace = stats["local_portfolio"]
        self.assertTrue(trace["enabled"])
        self.assertTrue(trace["attempts"])
        self.assertTrue(all(
            len(attempt["contributions"]) >= 2
            for attempt in trace["attempts"]
        ))
        self.assertEqual(trace["whole_circuit_fallbacks"], 0)
        self.assertTrue(
            {"pattern", "translation", "affinity"} & set(trace["proposers"])
        )

    def test_real_joint_candidate_commits_multiple_algorithms_together(self):
        # Exercise this topology-specific opportunity without relying on
        # the default layout selecting a topology backbone.
        from verilog2tc.tc_topology_layout import layout_topology
        from verilog2tc.tc_validation import validate_layout

        graph = full_adder()
        config = LayoutConfig()
        recognition = recognize(graph)
        topology = layout_topology(graph, config, recognition=recognition)

        def assess(name, positions, wires, trace, seconds, *, rotations=None):
            board = dict(components=build_tc_comps(graph, positions, rotations=rotations), wires=wires)
            geometry = validate_layout(graph, board)
            width, height = geometry.bounds
            return Candidate(name, positions, board, {}, trace, (width+1)*(height+1))

        base = assess("topology", topology.positions, topology.wires, {}, 0, rotations=topology.rotations)
        result, trace = apply_local_portfolio(graph, recognition, config, base, assess)
        accepted = [
            attempt for attempt in trace["attempts"]
            if attempt["accepted"]
        ]
        self.assertTrue(accepted)
        self.assertTrue(all(
            len(attempt["contributions"]) >= 2 for attempt in accepted
        ))
        self.assertLess(result.score, base.score)
        self.assertEqual(trace["whole_circuit_fallbacks"], 0)


if __name__ == "__main__":
    unittest.main()
