import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from types import SimpleNamespace

from verilog2tc.tc_floorplan import plan
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_geometry import check_geometry, footprint
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_layout_debug import write_debug
from verilog2tc.tc_layout_invariants import port_order
from verilog2tc.tc_network_topology import analyze_network_topology
from verilog2tc.tc_physical_rules import PhysicalRules
from verilog2tc.tc_route import Candidate, _select_candidates, build_tc_comps, route_and_emit
from verilog2tc.tc_spacing import SpacingPlan
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tc_topology_layout import (
    layout_topology,
    materialize_floorplan,
    placement_candidate_cost,
)
from verilog2tc.tc_validation import validate_layout


def chain_graph():
    graph = TCNetlist("topology_chain")
    value = graph.cc_input(1, "a")
    for _ in range(5):
        value = graph.not1(value)
    graph.cc_output(value, 1, "y")
    return graph


def ripple_graph(width=4):
    graph = TCNetlist("topology_ripple")
    a, b = (graph.cc_input(width, label) for label in ("a", "b"))
    carry = graph.cc_input(1, "carry_in")
    totals = []
    for bit in range(width):
        lhs, rhs = graph.slice(a, bit, 1), graph.slice(b, bit, 1)
        propagate = graph.xor1(lhs, rhs)
        totals.append(graph.xor1(propagate, carry))
        carry = graph.or1(graph.and1(lhs, rhs), graph.and1(propagate, carry))
    graph.cc_output(graph.concat_many(totals), width, "sum")
    graph.cc_output(carry, 1, "carry")
    return graph


def fanout_graph():
    graph = TCNetlist("topology_fanout")
    source = graph.cc_input(1, "shared")
    for index in range(6):
        graph.cc_output(source, 1, f"y{index}")
    return graph


class TopologyLayoutTests(unittest.TestCase):
    def test_materialized_floorplan_uses_measured_footprints_without_collisions(self):
        graph = chain_graph()
        floorplan = plan(graph, recognize(graph), LayoutConfig(), orientation="wide", compact=True)
        positions = materialize_floorplan(graph, floorplan)
        components = build_tc_comps(graph, positions)
        check_geometry(components, [])
        columns = len({x for x, _ in floorplan.slots.values()})
        points = [point for component in components
                  for point in (*footprint(component["kind"], component["pos"], component["rot"]).body,
                                *footprint(component["kind"], component["pos"], component["rot"]).inputs,
                                *footprint(component["kind"], component["pos"], component["rot"]).outputs)]
        width = max(x for x, _ in points) - min(x for x, _ in points)
        self.assertLess(width, max(20, columns * 9))
        self.assertEqual(set(positions), set(range(len(graph.nodes))))

    def test_candidate_cost_penalizes_global_area_growth(self):
        compact = placement_candidate_cost(
            routed=True, shift=0, wire_length=24, wire_bends=2,
            area_delta=0, alignment=1,
        )
        expanded = placement_candidate_cost(
            routed=True, shift=1, wire_length=2, wire_bends=0,
            area_delta=200, alignment=1,
        )
        self.assertGreater(expanded, compact)

    def test_adaptive_spacing_materializes_nonuniform_local_boundaries(self):
        graph = TCNetlist("spacing_parallel")
        a = graph.cc_input(1, "a")
        b = graph.cc_input(1, "b")
        left = graph.and1(a, b)
        right = graph.or1(a, b)
        graph.cc_output(left, 1, "all")
        graph.cc_output(right, 1, "any")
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
        floorplan = SimpleNamespace(slots=slots)
        topology = analyze_network_topology(graph, analyze_nets(graph), recognize(graph))
        spacing = SpacingPlan(LayoutConfig().geometry, PhysicalRules())
        spacing.seed_floorplan(graph, floorplan, topology)
        spacing.expand(0, 0, 1, "local congestion")

        positions = materialize_floorplan(
            graph, floorplan, topology, spacing=spacing,
        )
        self.assertEqual(set(positions), set(range(len(graph.nodes))))
        self.assertGreater(len({d.actual for d in spacing.snapshot()}), 1)

    def test_point_to_point_trace_has_no_global_backbone(self):
        config = ConfigResolver.resolve(mode="topology").config
        result = layout_topology(chain_graph(), config, max_expansions=4000)
        self.assertFalse(result.trace["skeletons"])
        spacing = result.trace["spacing"]
        self.assertTrue(spacing["decisions"])
        self.assertEqual({entry["actual"] for entry in spacing["decisions"]}, {1})

    def test_simple_combinations_complete_with_real_local_geometry(self):
        graph = chain_graph()
        result = layout_topology(graph, LayoutConfig(), max_expansions=4000)
        self.assertEqual(set(result.positions), set(range(len(graph.nodes))))
        self.assertTrue(result.wires)
        self.assertTrue(result.decisions)
        self.assertTrue(any(
            decision["strategy"] == "pin_growth"
            or decision["strategy"].startswith("pattern:")
            for decision in result.decisions
        ))
        board = {"components": build_tc_comps(
            graph, result.positions, rotations=result.rotations), "wires": result.wires}
        validate_layout(graph, board)

    def test_fanout_skeleton_is_profiled_and_traced(self):
        graph = fanout_graph()
        result = layout_topology(graph, LayoutConfig(), max_expansions=4000)
        source = next(node["id"] for node in graph.nodes if node["kind"] == "cc_input")
        self.assertIn(source, result.trace["skeletons"])
        self.assertTrue(result.trace["topology"]["profiles"])

    def test_carry_chain_keeps_one_normalized_slice_shape(self):
        graph = ripple_graph(4)
        result = layout_topology(graph, LayoutConfig(), max_expansions=12000)
        chain = next(structure for structure in recognize(graph).structures
                     if structure.kind == "carry_chain")
        shapes = []
        for nodes in chain.hints["slices"]:
            base_x, base_y = result.positions[nodes[0]]
            shapes.append(tuple(
                (result.positions[node][0] - base_x, result.positions[node][1] - base_y)
                for node in nodes
            ))
        self.assertEqual(len(set(shapes)), 1)

    def test_zero_budget_fails_explicitly(self):
        graph = chain_graph()
        with self.assertRaisesRegex(RuntimeError, "exhausted"):
            layout_topology(graph, LayoutConfig(), max_expansions=0)


class TopologyIntegrationTests(unittest.TestCase):
    def test_output_ports_keep_declared_bus_order_after_skeleton_growth(self):
        graph = TCNetlist("port_order")
        b = graph.cc_input(1, "operand[1]")
        a = graph.cc_input(1, "operand[0]")
        graph.cc_output(graph.and1(a, b), 1, "result[1]")
        graph.cc_output(graph.or1(a, b), 1, "result[0]")
        result = layout_topology(graph, LayoutConfig(), max_expansions=4000)
        outputs = port_order(graph.nodes, "cc_output")
        self.assertEqual(
            [node for node in sorted(outputs, key=lambda n: result.positions[n][1])],
            outputs,
        )

    def test_successful_topology_candidate_precedes_semantic_fallback(self):
        def candidate(name, score):
            return Candidate(name, {}, {}, {
                "width": 10, "height": 10, "wire_crossings": 0,
                "mandatory_invariant_failures": 0,
            }, {}, score)

        ordered = _select_candidates([
            candidate("semantic-wide+packed+maze", 0.1),
            candidate("topology-adaptive", 0.9),
        ], "topology")
        self.assertEqual(ordered[0].name, "topology-adaptive")

    def test_topology_mode_exports_and_writes_diagnostics(self):
        graph = chain_graph()
        debug = {}
        blob, stats = route_and_emit(
            graph, layout="topology", verbose=False, debug=debug,
        )
        self.assertTrue(blob)
        self.assertEqual(stats["layout"], "topology-adaptive")
        self.assertEqual(debug["metrics"]["unconnected_pins"], 0)
        self.assertTrue(debug["topology"]["profiles"])
        self.assertTrue(debug["topology"]["independent_completion"])
        self.assertFalse(debug["topology"]["used_semantic_fallback"])
        self.assertIn("pin_driven", debug["topology"]["strategy_counts"])
        self.assertEqual(
            debug["topology"]["region_strategies"]["flexible_logic"],
            "pin_growth",
        )
        with TemporaryDirectory() as scratch:
            directory = Path(scratch)
            write_debug(
                directory, debug, graph, layout=True, routing=True, svg=True,
            )
            names = {path.name for path in directory.iterdir()}
            self.assertIn("topology_trace.json", names)
            self.assertIn("skeletons.json", names)
            self.assertIn("stage_topology.svg", names)
            self.assertTrue({
                "stage_netlist.svg",
                "stage_key_nets.svg",
                "stage_initial_skeletons.svg",
                "stage_skeleton_candidates.svg",
                "stage_functional_fill.svg",
                "stage_skeleton_adjustments.svg",
            } <= names)
            key_nets = (directory / "stage_key_nets.svg").read_text(encoding="utf-8")
            final = (directory / "preview.svg").read_text(encoding="utf-8")
            self.assertNotEqual(key_nets, final)

    def test_topology_failure_falls_back_to_semantic(self):
        graph = chain_graph()
        debug = {}
        with patch(
            "verilog2tc.tc_topology_layout.layout_topology",
            side_effect=RuntimeError("synthetic topology failure"),
        ):
            blob, stats = route_and_emit(
                graph, layout="topology", verbose=False, debug=debug,
            )
        self.assertTrue(blob)
        self.assertTrue(stats["layout"].startswith("semantic-"))
        self.assertTrue(any(
            item.get("candidate") == "topology-adaptive"
            for item in debug["rejected"]
        ))


if __name__ == "__main__":
    unittest.main()
