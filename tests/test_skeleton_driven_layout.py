import unittest
from dataclasses import replace
from unittest.mock import patch

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_network_topology import analyze_network_topology
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tc_topology_layout import _connectivity_layout, layout_topology


def combinational_chain():
    graph = TCNetlist("pin_growth_chain")
    value = graph.cc_input(1, "a")
    for _ in range(4):
        value = graph.not1(value)
    graph.cc_output(value, 1, "y")
    return graph


def shared_fanout(consumers=7):
    graph = TCNetlist("skeleton_fanout")
    source = graph.cc_input(1, "shared")
    sinks = [graph.cc_output(source, 1, f"y{index}") for index in range(consumers)]
    return graph, source, sinks


def similar_consumer_nets():
    graph = TCNetlist("parallel_signals")
    a, b, c = (graph.cc_input(1, label) for label in ("a", "b", "c"))
    common = [graph.and1(a, b), graph.or1(a, b), graph.xor1(a, b)]
    local = graph.not1(c)
    for index, value in enumerate([*common, local]):
        graph.cc_output(value, 1, f"y{index}")
    return graph, (a, b), common


def primitive_layout(graph, *, pitch=8, displacement=(0, 0)):
    recognition = recognize(graph)
    topology = analyze_network_topology(
        graph, analyze_nets(graph), recognition,
    )
    return _connectivity_layout(
        graph, topology, LayoutConfig(), pitch=pitch, budget=4000,
        displacement=displacement,
    )


class SkeletonDrivenLayoutTests(unittest.TestCase):
    def test_simple_chain_uses_pin_growth_without_floorplan_columns(self):
        graph = combinational_chain()
        positions, rotations, decisions, events, planned, seeds, expansions = (
            primitive_layout(graph)
        )
        self.assertEqual(set(positions), set(range(len(graph.nodes))))
        self.assertIn("pin_growth", {decision["strategy"] for decision in decisions})
        self.assertEqual(planned, {})

    def test_shared_input_skeleton_is_created_before_consumers_are_placed(self):
        graph, source, sinks = shared_fanout()
        positions, rotations, decisions, events, planned, seeds, expansions = (
            primitive_layout(graph)
        )
        created = next(index for index, event in enumerate(events)
                       if event["action"] == "create" and event["net"] == source)
        first_consumer = next(index for index, event in enumerate(events)
                              if event["action"] == "place_consumer"
                              and event["component"] in sinks)
        self.assertLess(created, first_consumer)
        self.assertGreaterEqual(sum(
            decision["strategy"].startswith("skeleton")
            for decision in decisions
        ), len(sinks))
        self.assertGreater(len(seeds), 0)

    def test_similar_consumer_sets_share_one_organizing_skeleton_group(self):
        graph, sources, consumers = similar_consumer_nets()
        result = layout_topology(graph, LayoutConfig(), max_expansions=6000)
        groups = {
            result.trace["network_groups"].get(str(net))
            for net in sources
        }
        self.assertEqual(len(groups), 1)
        self.assertIsNotNone(next(iter(groups)))
        self.assertTrue(all(
            decision["strategy"] in {"skeleton_access", "multi_skeleton_access"}
            for decision in result.decisions
            if decision["component"] in consumers
        ))

    def test_component_can_join_two_existing_skeletons(self):
        graph, (a, b), consumers = similar_consumer_nets()
        result = layout_topology(graph, LayoutConfig(), max_expansions=6000)
        junction = consumers[0]
        decision = next(item for item in result.decisions if item["component"] == junction)
        self.assertEqual(decision["strategy"], "multi_skeleton_access")
        self.assertEqual(set(decision["nets"]), {a, b})
        source_rows = sorted((result.positions[a][1], result.positions[b][1]))
        self.assertLess(source_rows[0], decision["position"][1])
        self.assertLess(decision["position"][1], source_rows[1])

    def test_skeleton_pitch_changes_later_component_candidates(self):
        graph, source, sinks = shared_fanout(8)
        narrow = primitive_layout(graph, pitch=8)[0]
        wide = primitive_layout(graph, pitch=16)[0]
        narrow_ys = [narrow[node][1] for node in sinks]
        wide_ys = [wide[node][1] for node in sinks]
        self.assertNotEqual(narrow_ys, wide_ys)
        self.assertGreater(
            max(wide_ys) - min(wide_ys),
            max(narrow_ys) - min(narrow_ys),
        )

    def test_moving_initial_skeleton_changes_later_component_coordinates(self):
        graph, sources, sinks = similar_consumer_nets()
        original = primitive_layout(graph, displacement=(0, 0))[0]
        moved = primitive_layout(graph, displacement=(0, 5))[0]
        original_candidates = {
            node: position for node, position in original.items()
        }
        moved_candidates = {
            node: position for node, position in moved.items()
        }
        self.assertTrue(any(
            original_candidates[node] != moved_candidates[node]
            for node in sinks
        ))

    def test_skeleton_extends_after_actual_access_requires_more_reach(self):
        graph, source, _ = shared_fanout(9)
        events = primitive_layout(graph)[3]
        actions = [event["action"] for event in events
                   if event.get("net") == source]
        self.assertIn("extend", actions)
        self.assertEqual(actions[0], "create")

    def test_point_to_point_connection_has_no_global_skeleton(self):
        graph = combinational_chain()
        result = layout_topology(graph, LayoutConfig(), max_expansions=4000)
        self.assertEqual(result.trace["skeletons"], {})
        self.assertEqual(result.trace["strategy_counts"]["skeleton_driven"], 0)

    def test_large_flat_design_uses_local_structured_fallback(self):
        graph = TCNetlist("large_scale_guard")
        value = graph.cc_input(1, "a")
        for _ in range(230):
            value = graph.not1(value)
        graph.cc_output(value, 1, "y")
        config = LayoutConfig()
        config = replace(
            config,
            topology=replace(config.topology, flat_leaf_component_limit=64),
        )
        result = layout_topology(graph, config, max_expansions=4000)
        self.assertTrue(result.trace["used_semantic_floorplan"])
        self.assertEqual(
            result.trace["region_strategies"]["flexible_logic"],
            "structural_only",
        )


if __name__ == "__main__":
    unittest.main()
