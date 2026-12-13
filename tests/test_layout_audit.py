import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from tools.benchmark_topology_builtins import chain, register_bank, ripple
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_hierarchical_layout import Chip, Instance, Port, render_module
from verilog2tc.tc_layout_config import LayoutConfig, PhaseTimeBudgets
from verilog2tc.tc_layout_invariants import check_invariants, mandatory_failures
from verilog2tc.tc_layout_observatory import _status
from verilog2tc.tc_route import build_tc_comps, route_and_emit, RoutingFailure
from verilog2tc.tc_semantic_metrics import semantic_cost
from verilog2tc.tc_channels import route_channels
from verilog2tc.tc_network_topology import analyze_network_topology
from verilog2tc.tc_search_budget import PhaseTimeout, SearchBudget, timed
from verilog2tc.tc_spacing import SpacingPlan
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology_layout import TopologyRouteFailure
from verilog2tc.tc_validation import validate_layout
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


class LayoutAuditTests(unittest.TestCase):
    def test_hierarchy_final_geometry_by_permanent_id(self):
        for graph in (register_bank(), ripple(4)):
            blob, info = render_module(graph, [], 123, "audit", LayoutConfig())
            board = parse_circuit_bytes(blob, legacy_fallback=False)
            parts = {c["permanent_id"]: c for c in board["components"]}
            expected = build_tc_comps(graph, {n["id"]: (0, 0) for n in graph.nodes})
            positions = {n: parts[c["permanent_id"]]["pos"] for n, c in enumerate(expected)}
            checks = check_invariants(graph, recognize(graph), positions)
            self.assertTrue(any(c.mandatory for c in checks))
            self.assertFalse(mandatory_failures(checks))
            self.assertEqual(info["semantic"]["mandatory_invariant_failures"], 0)
            self.assertEqual(info["wire_length"], validate_layout(graph, board).length)

    def test_no_rotation_in_topology_and_affinity(self):
        graph, _ = map_yosys_to_tc(*run_yosys_to_json(["tests/test_bitops.v"], "bitops_unit"))
        base = LayoutConfig()
        config = replace(base, placement=replace(base.placement, allow_rotations=False))
        blob, stats = route_and_emit(graph, layout="topology", fallback="local", config=config, verbose=False)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        validate_layout(graph, board)
        self.assertFalse(any(c["rot"] for c in board["components"]))

    def test_straightness_is_diagnostic_not_an_inverted_penalty(self):
        self.assertEqual(semantic_cost(dict(datapath_discontinuity=0, main_datapath_straightness=1)), 0)
        self.assertEqual(semantic_cost(dict(datapath_discontinuity=1, main_datapath_straightness=0)), 1)

    def test_global_replacement_is_not_independent(self):
        debug = {}
        with patch("verilog2tc.tc_topology_layout._route_positions", side_effect=TopologyRouteFailure((0,))):
            _, stats = route_and_emit(chain(), layout="topology", fallback="adaptive", debug=debug, verbose=False)
            self.assertEqual(stats["layout"], "topology-channels-fallback")
            self.assertTrue(stats["search"]["whole_circuit_fallback"])
            self.assertIn("global_relayout", stats["search"]["fallback_scopes"])
            self.assertFalse(debug["topology"]["independent_completion"])
            self.assertFalse(_status(stats, debug["topology"])["independent"])
            for policy in ("local", "strict"):
                with self.assertRaises(RoutingFailure):
                    route_and_emit(chain(), layout="topology", fallback=policy, verbose=False)

    def test_seed_retry_keeps_placement_but_reroutes_globally(self):
        status = _status({"layout": "topology-adaptive"},
                         {"final_route_mode": "maze_unseeded", "seed_retry": True})
        self.assertEqual(status["topology_completion"], "global_reroute")
        self.assertFalse(status["whole_circuit_fallback"])
        self.assertFalse(status["local_fallbacks"])

    def test_phase_limits_apply_to_all_backends(self):
        for phase in ("placement", "routing"):
            base = LayoutConfig()
            cfg = replace(base, optimization=replace(base.optimization,
                phase_time_budgets_seconds=PhaseTimeBudgets(**{phase: 1e-12})))
            for layout in ("channels", "semantic", "maze", "topology", "constructive", "auto"):
                with self.subTest(layout=layout, phase=phase), self.assertRaisesRegex(
                        RoutingFailure, phase+" time budget"):
                    route_and_emit(chain(), layout=layout, config=cfg, verbose=False)

    def test_refinement_timeout_retains_valid_board(self):
        base = LayoutConfig()
        cfg = replace(base, optimization=replace(base.optimization,
            phase_time_budgets_seconds=PhaseTimeBudgets(refinement=1e-12)))
        for layout in ("channels", "topology"):
            graph = register_bank()
            blob, stats = route_and_emit(graph, layout=layout, config=cfg, verbose=False)
            validate_layout(graph, parse_circuit_bytes(blob, legacy_fallback=False))
            self.assertIn("refinement", stats["search"]["budget"]["exhausted"])
            self.assertNotIn("refine", stats["layout"])

    def test_phase_charging_excludes_nested_work_and_accumulates(self):
        now = [0]
        budget = SearchBudget(PhaseTimeBudgets(placement=3))

        @timed("routing")
        def route():
            now[0] += 5

        @timed("placement")
        def try_candidate():
            now[0] += 1
            route()
            now[0] += 1

        with patch("verilog2tc.tc_search_budget.monotonic", lambda: now[0]), budget.activate():
            try_candidate()
            self.assertEqual(budget.elapsed["placement"], 2)
            self.assertEqual(budget.elapsed["routing"], 5)
            with self.assertRaisesRegex(PhaseTimeout, "placement"):
                try_candidate()

    def test_geometry_minimums_survive_contraction_and_channel_planning(self):
        graph = chain()
        slots = {n["id"]: (n["id"], 0) for n in graph.nodes}
        graph.instance_paths.update({n: ("left" if n < 3 else "right",) for n in slots})
        base = LayoutConfig()
        geometry = replace(base.geometry, minimum_layer_gap=3, minimum_module_gap=6,
                           wire_clearance=3, adaptive_space=True)
        spacing = SpacingPlan(geometry)
        nets = analyze_nets(graph)
        topology = analyze_network_topology(graph, nets, recognize(graph))
        spacing.seed_floorplan(graph, SimpleNamespace(slots=slots, region_of={}), topology)
        for boundary, minimum in ((0, 3), (2, 6)):
            spacing.contract(0, boundary, 0, "test")
            self.assertEqual(spacing.gap(0, boundary), minimum)
        trace = {}
        route_channels(graph, config=replace(base, geometry=geometry), net_info=nets, trace=trace)
        self.assertEqual({abs(track["pitch"]) for track in trace["channels"]}, {3})

    def test_parent_with_child_retains_bank_pitch_after_bridging(self):
        graph = register_bank()
        graph.cc_output(graph.cc_input(1, "external_d"), 1, "child_d")
        graph.cc_output(graph.cc_input(1, "child_q"), 1, "external_q")
        chip = Chip(1234, (Port("d", "input", 1, (-3, 0)), Port("q", "output", 1, (3, 0))))
        child = Instance("u", chip, {"d": "child_d", "q": "child_q"}, 123456)
        blob, info = render_module(graph, [child], 123, "audit", LayoutConfig())
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        parts = {c["permanent_id"]: c["pos"] for c in board["components"]}
        self.assertIn(child.permanent_id, parts)
        expected = build_tc_comps(graph, {n["id"]: (0, 0) for n in graph.nodes})
        bank = next(s for s in recognize(graph).structures if s.kind == "register_bank")
        coords = [parts[expected[n]["permanent_id"]] for n in bank.nodes]
        steps = {(x2-x, y2-y) for (x, y), (x2, y2) in zip(coords, coords[1:])}
        self.assertEqual(len(steps), 1)
        self.assertEqual(info["semantic"]["mandatory_invariant_failures"], 0)
