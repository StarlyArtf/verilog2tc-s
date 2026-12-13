import unittest
from dataclasses import replace
from types import SimpleNamespace

from verilog2tc.tc_geometry import check_geometry
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import GeometryOptions
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_network_topology import analyze_network_topology
from verilog2tc.tc_physical_rules import PhysicalRules
from verilog2tc.tc_route import build_tc_comps
from verilog2tc.tc_spacing import SpacingPlan
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology_layout import (
    TopologyRouteFailure,
    _contract_with_spacing,
    _route_with_spacing,
)
from verilog2tc.tc_topology import analyze_nets


def point_to_point_graph():
    graph = TCNetlist("spacing_point")
    a = graph.cc_input(1, "a")
    y = graph.not1(a)
    graph.cc_output(y, 1, "y")
    return graph


def parallel_graph():
    graph = TCNetlist("spacing_parallel")
    a = graph.cc_input(1, "a")
    b = graph.cc_input(1, "b")
    graph.cc_output(graph.and1(a, b), 1, "all")
    graph.cc_output(graph.or1(a, b), 1, "any")
    return graph


class AdaptiveSpacingTests(unittest.TestCase):
    def _plan(self, graph, slots):
        floorplan = SimpleNamespace(slots=slots, region_of={})
        nets = analyze_nets(graph)
        topology = analyze_network_topology(graph, nets, recognize(graph))
        spacing = SpacingPlan(
            GeometryOptions(
                minimum_component_gap=1,
                preferred_component_gap=4,
                adaptive_space=True,
            ),
            PhysicalRules(),
        )
        spacing.seed_floorplan(graph, floorplan, topology)
        return spacing

    def test_zero_preferred_gap_cannot_make_overlapping_components_legal(self):
        graph = point_to_point_graph()
        positions = {node["id"]: (0, 0) for node in graph.nodes}
        components = build_tc_comps(graph, positions)
        with self.assertRaisesRegex(AssertionError, "collision"):
            check_geometry(components, [])
        self.assertGreaterEqual(
            PhysicalRules().minimum_component_gap(0),
            1,
        )

    def test_single_point_to_point_connection_uses_physical_minimum(self):
        graph = point_to_point_graph()
        a = graph.nodes[0]["id"]
        y = graph.nodes[2]["id"]
        spacing = self._plan(graph, {a: (0, 0), graph.nodes[1]["id"]: (1, 0), y: (2, 0)})

        self.assertEqual(spacing.gap(0, 0), 1)
        self.assertEqual(spacing.gap(0, 1), 1)
        self.assertEqual(
            {decision.actual for decision in spacing.snapshot()},
            {1},
        )

    def test_parallel_nets_expand_only_their_local_boundary(self):
        graph = parallel_graph()
        by_kind = {}
        for node in graph.nodes:
            by_kind.setdefault(node["kind"], []).append(node["id"])
        slots = {
            by_kind["cc_input"][0]: (0, 0),
            by_kind["cc_input"][1]: (0, 1),
            by_kind["and_bit"][0]: (1, 0),
            by_kind["or_bit"][0]: (1, 1),
            by_kind["cc_output"][0]: (2, 0),
            by_kind["cc_output"][1]: (2, 1),
        }
        spacing = self._plan(graph, slots)

        self.assertGreater(spacing.gap(0, 0), 1)
        other = spacing.gap(0, 1)
        spacing.expand(0, 0, 1, "local congestion")
        self.assertEqual(spacing.gap(0, 1), other)
        self.assertGreater(
            len({decision.actual for decision in spacing.snapshot()}), 1
        )

    def test_demand_can_expand_then_be_released(self):
        graph = point_to_point_graph()
        slots = {
            graph.nodes[0]["id"]: (0, 0),
            graph.nodes[1]["id"]: (1, 0),
            graph.nodes[2]["id"]: (2, 0),
        }
        spacing = self._plan(graph, slots)
        spacing.expand(0, 0, 2, "congestion")
        self.assertEqual(spacing.gap(0, 0), 3)
        self.assertTrue(spacing.contract(0, 0, 1, "demand removed"))
        self.assertEqual(spacing.gap(0, 0), 1)

    def test_route_failure_expands_only_its_local_boundary_before_retry(self):
        graph = point_to_point_graph()
        floorplan = SimpleNamespace(slots={
            graph.nodes[0]["id"]: (0, 0),
            graph.nodes[1]["id"]: (1, 0),
            graph.nodes[2]["id"]: (2, 0),
        })
        topology = analyze_network_topology(graph, analyze_nets(graph), recognize(graph))
        config = LayoutConfig()
        config = replace(
            config,
            geometry=replace(config.geometry, adaptive_space=True),
        )
        spacing = SpacingPlan(config.geometry)
        spacing.seed_floorplan(graph, floorplan, topology)
        attempts = []

        def route_once(graph_arg, positions, rotations, route_config, **kwargs):
            self.assertIs(graph_arg, graph)
            attempts.append(dict(positions))
            if len(attempts) == 1:
                raise TopologyRouteFailure((0,))
            return [], {"route_failed_nets": 0}

        positions, _, _, events = _route_with_spacing(
            graph, floorplan, {}, config, spacing, topology,
            route_fn=route_once,
        )

        self.assertEqual(len(attempts), 2)
        self.assertGreater(spacing.gap(0, 0), 1)
        self.assertEqual(spacing.gap(0, 1), 1)
        self.assertEqual(events[0]["failed_nets"], [0])
        self.assertEqual(events[0]["expanded"], [[0, 0]])
        self.assertEqual(set(positions), set(range(len(graph.nodes))))

    def test_leftward_failure_expands_every_crossed_boundary(self):
        graph = TCNetlist("spacing_leftward")
        source = graph.cc_input(1, "a")
        right = graph.not1(source)
        left = graph.not1(right)
        graph.cc_output(left, 1, "y")
        floorplan = SimpleNamespace(slots={
            source: (0, 1),
            right: (3, 0),
            left: (0, 0),
            graph.nodes[-1]["id"]: (1, 1),
        })
        topology = analyze_network_topology(
            graph, analyze_nets(graph), recognize(graph)
        )
        config = replace(
            LayoutConfig(),
            geometry=replace(LayoutConfig().geometry, adaptive_space=True),
        )
        spacing = SpacingPlan(config.geometry)
        spacing.seed_floorplan(graph, floorplan, topology)
        attempts = []

        def route_once(graph_arg, positions, rotations, route_config, **kwargs):
            self.assertIs(graph_arg, graph)
            attempts.append(dict(positions))
            if len(attempts) == 1:
                raise TopologyRouteFailure((right,))
            return [], {"route_failed_nets": 0}

        positions, _, _, events = _route_with_spacing(
            graph, floorplan, {}, config, spacing, topology,
            route_fn=route_once,
        )

        self.assertEqual(len(attempts), 2)
        self.assertGreater(spacing.gap(0, 0), 1)
        self.assertGreater(spacing.gap(0, 1), 1)
        self.assertEqual(events[0]["failed_nets"], [right])
        self.assertEqual(
            events[0]["expanded"],
            [[0, 0], [0, 1]],
        )
        self.assertEqual(set(positions), set(range(len(graph.nodes))))

    def test_successful_route_releases_extra_local_gap(self):
        graph = point_to_point_graph()
        floorplan = SimpleNamespace(slots={
            graph.nodes[0]["id"]: (0, 0),
            graph.nodes[1]["id"]: (1, 0),
            graph.nodes[2]["id"]: (2, 0),
        })
        topology = analyze_network_topology(graph, analyze_nets(graph), recognize(graph))
        config = LayoutConfig()
        config = replace(
            config,
            geometry=replace(config.geometry, adaptive_space=True),
        )
        spacing = SpacingPlan(config.geometry)
        spacing.seed_floorplan(graph, floorplan, topology)
        spacing.expand(0, 0, 3, "temporary demand")

        def route_ok(graph_arg, positions, rotations, route_config, **kwargs):
            return [], {"route_failed_nets": 0}

        positions, _, _, events = _contract_with_spacing(
            graph, floorplan, {}, config, spacing, topology,
            route_fn=route_ok,
        )

        self.assertEqual(spacing.gap(0, 0), 1)
        self.assertTrue(events)
        self.assertEqual(set(positions), set(range(len(graph.nodes))))


if __name__ == "__main__":
    unittest.main()
