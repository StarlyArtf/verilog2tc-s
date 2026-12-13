import unittest

from tools.benchmark_topology_builtins import DESIGNS
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_network_topology import analyze_network_topology
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tc_topology_patterns import (
    extract_topology_patterns,
    resolve_pattern_ownership,
)
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


def extract(graph):
    recognition = recognize(graph)
    topology = analyze_network_topology(graph, analyze_nets(graph), recognition)
    return graph, recognition, topology, extract_topology_patterns(
        graph, recognition, topology
    )


class TopologyPatternTests(unittest.TestCase):
    def test_fanout_is_a_fork_pattern_with_one_driver_and_all_consumers(self):
        _, _, _, patterns = extract(DESIGNS["fanout"]())
        forks = [pattern for pattern in patterns if pattern.kind == "fork"]

        self.assertEqual(len(forks), 1)
        self.assertEqual(set(forks[0].nodes), set(range(10)))
        self.assertTrue(forks[0].boundary_nets)
        self.assertTrue(any("consumers" in relation for relation in forks[0].relations))

    def test_mux_tree_is_a_join_pattern_using_recognized_relations(self):
        _, _, _, patterns = extract(DESIGNS["mux8"]())
        joins = [
            pattern for pattern in patterns
            if pattern.kind == "join" and "mux_tree" in pattern.relations
        ]

        self.assertTrue(joins)
        self.assertEqual(joins[0].source, "recognition:mux_tree")
        self.assertGreaterEqual(len(joins[0].anchor_nodes), 3)

    def test_register_bank_and_ripple_map_to_repeat_patterns(self):
        _, _, _, bank = extract(DESIGNS["register_bank"]())
        _, _, _, ripple = extract(DESIGNS["ripple4"]())

        self.assertTrue(any(
            pattern.kind == "repeat" and "register_bank" in pattern.relations
            for pattern in bank
        ))
        self.assertTrue(any(
            pattern.kind == "repeat" and "carry_chain" in pattern.relations
            for pattern in ripple
        ))

    def test_bundle_and_spine_patterns_come_from_network_topology(self):
        _, _, _, patterns = extract(DESIGNS["shared_consumers"]())

        self.assertTrue(any(pattern.kind == "bundle" for pattern in patterns))
        self.assertTrue(any(pattern.kind == "spine" for pattern in patterns))

    def test_chain_and_auxiliary_attachment_are_preserved(self):
        _, _, _, patterns = extract(DESIGNS["chain"]())
        kinds = {pattern.kind for pattern in patterns}

        self.assertIn("chain", kinds)
        self.assertIn("attach", kinds)

    def test_counter_feedback_is_exposed_as_loop_patterns(self):
        design, top = run_yosys_to_json(
            ["tests/test_counter_fsm.v"], "counter_fsm", verbose=False
        )
        graph, _ = map_yosys_to_tc(design, top)
        _, _, _, patterns = extract(graph)

        self.assertTrue(any(pattern.kind == "loop" for pattern in patterns))

    def test_shared_internal_source_and_join_form_fork_join_pattern(self):
        graph = TCNetlist("fork_join_pattern")
        source = graph.cc_input(1, "a")
        entry = graph.not1(source)
        left = graph.not1(entry)
        right = graph.not1(entry)
        join = graph.xor1(left, right)
        graph.cc_output(join, 1, "y")
        _, _, _, patterns = extract(graph)

        pattern = next(item for item in patterns if item.kind == "fork_join")
        self.assertEqual(pattern.anchor_nodes, (1, 4))
        self.assertIn("shared_entry_exit", pattern.preferences)

    def test_ownership_is_unique_and_mux_join_beats_generic_chain(self):
        graph, _, _, patterns = extract(DESIGNS["mux8"]())
        owners = resolve_pattern_ownership(patterns, graph=graph)

        self.assertEqual(set(owners), set(range(len(graph.nodes))))
        join_ids = {pattern.id for pattern in patterns if pattern.kind == "join"}
        mux_nodes = {
            node for pattern in patterns if pattern.id in join_ids
            for node in pattern.nodes
        }
        self.assertTrue(all(owners[node] in join_ids for node in mux_nodes))


if __name__ == "__main__":
    unittest.main()
