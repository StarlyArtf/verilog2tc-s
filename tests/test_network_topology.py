import unittest

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import TopologyOptions
from verilog2tc.tc_network_topology import analyze_network_topology
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology import analyze_nets


class NetworkTopologyTests(unittest.TestCase):
    @staticmethod
    def shared_consumer_graph():
        graph = TCNetlist("shared_consumers")
        a, b, c = (graph.cc_input(1, label) for label in ("a", "b", "c"))
        first = graph.and1(a, b)
        second = graph.or1(a, b)
        third = graph.xor1(a, b)
        local = graph.not1(c)
        graph.cc_output(first, 1, "first")
        graph.cc_output(second, 1, "second")
        graph.cc_output(third, 1, "third")
        graph.cc_output(local, 1, "local")
        return graph, (a, b, c), (first, second, third, local)

    def test_exact_consumer_sets_form_a_shared_group(self):
        graph, (a, b, c), _ = self.shared_consumer_graph()
        topology = analyze_network_topology(graph, analyze_nets(graph), recognize(graph))
        self.assertIsNotNone(topology.shared_group(a))
        self.assertEqual(topology.shared_group(a), topology.shared_group(b))
        self.assertNotEqual(topology.shared_group(a), topology.shared_group(c))
        self.assertEqual(topology.profile(a).sink_nodes, topology.profile(b).sink_nodes)
        self.assertTrue(topology.profile(a).repeated)
        self.assertTrue(topology.profile(b).repeated)

    def test_only_organizing_shared_nets_become_skeletons(self):
        graph, (a, b, c), (first, _, _, _) = self.shared_consumer_graph()
        topology = analyze_network_topology(graph, analyze_nets(graph), recognize(graph))
        self.assertTrue(topology.profile(a).skeleton)
        self.assertTrue(topology.profile(b).skeleton)
        self.assertFalse(topology.profile(c).skeleton)
        self.assertFalse(topology.profile(first).skeleton)
        self.assertIn(a, topology.skeletons)
        self.assertIn(b, topology.skeletons)
        self.assertNotIn(first, topology.skeletons)

    def test_topology_output_is_deterministic(self):
        graph, _, _ = self.shared_consumer_graph()
        outputs = []
        for _ in range(2):
            topology = analyze_network_topology(graph, analyze_nets(graph), recognize(graph))
            outputs.append((
                topology.groups,
                topology.skeletons,
                tuple((net_id, topology.profile(net_id).rank)
                      for net_id in sorted(topology.profiles)),
            ))
        self.assertEqual(outputs[0], outputs[1])

    def test_highly_similar_consumer_sets_share_a_group(self):
        graph = TCNetlist("near_similar")
        a, b, one = (graph.cc_input(1, label) for label in ("a", "b", "one"))
        outputs = [graph.and1(a, b), graph.or1(a, b), graph.xor1(a, b), graph.xnor1(a, b)]
        outputs.append(graph.and1(b, one))
        for index, value in enumerate(outputs):
            graph.cc_output(value, 1, f"y{index}")
        topology = analyze_network_topology(graph, analyze_nets(graph), recognize(graph))
        self.assertIsNotNone(topology.shared_group(a))
        self.assertEqual(topology.shared_group(a), topology.shared_group(b))
        self.assertNotEqual(topology.shared_group(a), topology.shared_group(one))

    def test_consumer_similarity_threshold_changes_grouping(self):
        graph = TCNetlist("threshold_similarity")
        a, b, one = (graph.cc_input(1, label) for label in ("a", "b", "one"))
        outputs = [
            graph.and1(a, b), graph.or1(a, b), graph.xor1(a, b),
            graph.xnor1(a, b), graph.and1(b, one),
        ]
        for index, value in enumerate(outputs):
            graph.cc_output(value, 1, f"y{index}")
        permissive = analyze_network_topology(
            graph, analyze_nets(graph), recognize(graph),
            options=TopologyOptions(consumer_similarity_threshold=0.75),
        )
        strict = analyze_network_topology(
            graph, analyze_nets(graph), recognize(graph),
            options=TopologyOptions(consumer_similarity_threshold=0.95),
        )

        self.assertIsNotNone(permissive.shared_group(a))
        self.assertEqual(permissive.shared_group(a), permissive.shared_group(b))
        self.assertIsNone(strict.shared_group(a))

    def test_component_driven_strategy_removes_global_skeletons(self):
        graph, (a, b, _), _ = self.shared_consumer_graph()
        topology = analyze_network_topology(
            graph, analyze_nets(graph), recognize(graph),
            options=TopologyOptions(skeleton_strategy="component_driven"),
        )
        self.assertTrue(topology.profile(a).skeleton is False)
        self.assertTrue(topology.profile(b).skeleton is False)
        self.assertFalse(topology.skeletons)


if __name__ == "__main__":
    unittest.main()
