import unittest
from copy import deepcopy
from dataclasses import replace

from tools.benchmark_topology_builtins import chain, fanout, register_bank, ripple
from tools.feedback_fixtures import corridor_fixture, mixed_cases, routed_corridor_change
from verilog2tc.tc_adaptive_topology import strategy_for
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_channel_feedback import MacroChannel, apply_feedback, measure_demand
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_layout_feedback import FeedbackLevel, route_transaction, run_feedback
from verilog2tc.tc_layout_invariants import mandatory_failures, check_invariants
from verilog2tc.tc_layout_quality import _net_geometries
from verilog2tc.tc_layout_observatory import _build_stage
from verilog2tc.tc_macro_experiment import _edge_key, _read_placement
from verilog2tc.tc_physical_geometry import capture_geometry
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_skeleton_lifecycle import lifecycle, shared_paths, verify_skeleton
from verilog2tc.tc_spacing import SpacingPlan
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_validation import validate_layout


def compile_board(graph):
    blob, _ = route_and_emit(graph, layout="topology", verbose=False)
    return parse_circuit_bytes(blob, legacy_fallback=False)


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.config = LayoutConfig()

    def test_actual_expansion_satisfies_two_routed_intervals_with_local_motion(self):
        graph, previous, result, report = routed_corridor_change(self.config)
        self.assertIsNotNone(result)
        validate_layout(graph, result)
        self.assertEqual(report["before_demand"]["overflow"], (3,))
        self.assertEqual(report["before_demand"]["available_capacity"], 1)
        self.assertEqual(report["after_demand"]["available_capacity"], 2)
        self.assertEqual(report["after_demand"]["overflow"], ())
        self.assertEqual(set(report["changed_coordinates"]), {4, 5})
        actual = [track for track in report["transaction"]["tracks"] if track["actual"]]
        self.assertEqual({track["net"] for track in actual}, {2, 3})
        self.assertEqual({track["start"][0] for track in actual}, {27, 28})
        self.assertTrue({0, 1} <= set(report["transaction"]["preserved_nets"]))
        before = _read_placement(graph, previous)
        after = _read_placement(graph, result)
        self.assertEqual(before[0][6], after[0][6])
        self.assertEqual(_edge_key(wire for wire in before[2] if wire["net_id"] in {0, 1}),
                         _edge_key(wire for wire in after[2] if wire["net_id"] in {0, 1}))

    def test_actual_contraction_reduces_board_area_and_passes_lvs(self):
        graph, _, result, report = routed_corridor_change(self.config, roomy=True)
        self.assertIsNotNone(result)
        validate_layout(graph, result)
        self.assertGreater(report["before_demand"]["available_capacity"],
                           report["after_demand"]["available_capacity"])
        self.assertLess(report["after_metrics"]["full_circuit_bbox_area"],
                        report["before_metrics"]["full_circuit_bbox_area"])

    def test_exhausted_routing_transaction_rolls_back_board_and_scope(self):
        graph, baseline, tree, recognition, nets, channel, requests = corridor_fixture(self.config)
        saved = deepcopy(baseline)
        xy, rot, wires = _read_placement(graph, baseline)
        evidence = measure_demand(channel, nets, capture_geometry(graph, xy, rot, wires), wires, requests)
        moved, _, decisions = apply_feedback(self.config, (channel,), channel, evidence, xy, delta=1)
        snapshot = deepcopy(decisions)
        result, trace = route_transaction(
            graph, baseline, tree, recognition, nets, self.config, (xy, rot, wires), moved, {}, allowance=0,
        )
        self.assertIsNone(result)
        self.assertEqual(trace["code"], "ROUTING_BUDGET_EXHAUSTED")
        self.assertEqual(baseline, saved)
        self.assertEqual(decisions, snapshot)

    def test_fixed_obstacle_does_not_trigger_expansion(self):
        graph, baseline, _, _, nets, channel, requests = corridor_fixture(self.config)
        xy, rot, wires = _read_placement(graph, baseline)
        contract = capture_geometry(graph, xy, rot, wires)
        blocked = replace(contract, body_occupancy=contract.body_occupancy | {(27, 8)})
        result = measure_demand(channel, nets, blocked, wires, requests)
        self.assertEqual(result.cause, "FIXED_GEOMETRY_BLOCKED")
        self.assertEqual(result.expansion, 0)
        with self.assertRaisesRegex(ValueError, "No physical capacity"):
            apply_feedback(self.config, (channel,), channel, result, xy, delta=1)

    def test_no_spare_track_cannot_be_contracted(self):
        graph, baseline, _, _, nets, channel, requests = corridor_fixture(self.config)
        xy, rot, wires = _read_placement(graph, baseline)
        report = measure_demand(channel, nets, capture_geometry(graph, xy, rot, wires), wires, requests)
        with self.assertRaisesRegex(ValueError, "No physical capacity"):
            apply_feedback(self.config, (channel,), channel, report, xy, delta=-1)

    def test_spacing_scope_update_is_atomic_and_isolated(self):
        plan = SpacingPlan(self.config.geometry)
        one = plan.register_channel(0, "pair", (1, 2), actual=3, minimum=1, demand=2)
        two = plan.register_channel(0, "pair", (3, 4), actual=3, minimum=1, demand=2)
        independent = plan.register_channel(0, "other", (8,), actual=6, minimum=1, demand=1)
        plan.expand(*one, 1, "certified demand")
        self.assertEqual(tuple(plan.gap(*key) for key in (one, two, independent)), (4, 4, 6))
        plan.contract(*two, 3, "released tracks")
        self.assertEqual(tuple(plan.gap(*key) for key in (one, two, independent)), (3, 3, 6))

    def test_lifecycle_requires_genuine_shared_end_to_end_route(self):
        graph = fanout()
        board = compile_board(graph)
        geometry = _net_geometries(graph, board)[0]
        uses, connected = shared_paths(geometry)
        self.assertTrue(connected)
        def candidate_span(a, b):
            dx, dy = b[0]-a[0], b[1]-a[1]
            c = b[0]+dx, b[1]+dy
            return (a, c) if uses.get(tuple(sorted((b, c))), 0) >= 2 else None
        span = next(span for (a,b), count in uses.items() if count >= 2
                    for span in [candidate_span(a,b)] if span)
        verified = verify_skeleton(geometry, span)
        self.assertTrue(verified["readback_verified"])
        self.assertFalse(verify_skeleton(geometry, ((-100, -100),(-100,-98)))["readback_verified"])
        vertical = span[0][0] == span[1][0]
        axis = 0 if vertical else 1
        plan = {"net_id": 0, "scope": "root", "kind": "TRUNK_AND_BRANCH", "vertical": vertical,
                "lane": span[0][axis], "start": span[0][1-axis], "end": span[1][1-axis]}
        first, = lifecycle(graph, board, (plan,), placement_used={0})
        self.assertEqual(first["state"], "REPLACED")
        track = {"net":0, "start":span[0], "end":span[1], "actual":True, "retained_span":span}
        next_plan = plan | {"lane": plan["lane"]+1}
        second, = lifecycle(graph, board, (next_plan,), attempts=(track,), previous=(first,))
        self.assertEqual(second["state"], "READBACK_VERIFIED")
        self.assertEqual(second["net_id"], first["net_id"])
        self.assertEqual(second["previous_version"], first["skeleton_id"])
        self.assertEqual(second["history"][-2:], ["ROUTE_COMMITTED", "READBACK_VERIFIED"])

    def test_point_to_point_skeleton_is_not_required(self):
        graph = chain()
        board = compile_board(graph)
        plan = {"net_id":0,"scope":"chain","kind":"TRUNK_AND_BRANCH","vertical":True,
                "lane":20,"start":0,"end":12}
        record, = lifecycle(graph, board, (plan,), placement_used={0})
        self.assertEqual(record["state"], "NOT_REQUIRED")

    def test_unified_postprocessor_runs_on_frozen_chain(self):
        graph = chain()
        board = compile_board(graph)
        recognition = recognize(graph)
        with self.assertRaisesRegex(ValueError, "Blocked pin escape"):
            _build_stage(graph, recognition, self.config, board, {})
        unified = _build_stage(graph, recognition, self.config, board, {}, unified_access=True)
        validate_layout(graph, unified.board)
        result, trace = run_feedback(graph, board, board, self.config, FeedbackLevel.F)
        self.assertEqual(trace["postprocessing"]["unified"], "pass")
        self.assertGreaterEqual(trace["postprocessing"]["candidate_count"], 0)
        validate_layout(graph, result)

    def test_bank_and_carry_hold_actual_invariants_after_feedback(self):
        for graph in (register_bank(), ripple(3)):
            with self.subTest(name=graph.name):
                board = compile_board(graph)
                result, trace = run_feedback(graph, board, board, self.config, FeedbackLevel.G)
                validate_layout(graph, result)
                positions, _, _ = _read_placement(graph, result)
                self.assertFalse(mandatory_failures(check_invariants(graph, recognize(graph), positions)))
                self.assertLessEqual(trace["budget"]["board_trials"], 3)

    def test_simple_chain_opt_in_skips_macro_search_and_preserves_bytes(self):
        graph = chain()
        baseline, _ = route_and_emit(graph, layout="topology", verbose=False)
        result, stats = route_and_emit(graph, layout="topology", verbose=False, topology_feedback=True)
        self.assertEqual(result, baseline)
        self.assertEqual(stats["adaptive_topology"]["status"], "not_triggered")
        self.assertEqual(stats["adaptive_topology"]["stages"], [])

    def test_production_policy_is_not_name_driven_and_is_reproducible(self):
        graph, _ = mixed_cases()
        strategy = strategy_for(graph, self.config)
        graph.name = "chain"
        self.assertEqual(strategy_for(graph, self.config), strategy)
        one, info = route_and_emit(graph, layout="topology", verbose=False, topology_feedback=True)
        two, _ = route_and_emit(graph, layout="topology", verbose=False, topology_feedback=True)
        self.assertEqual(one, two)
        result = parse_circuit_bytes(one, legacy_fallback=False)
        validate_layout(graph, result)
        policy = info["adaptive_topology"]
        self.assertLessEqual(policy["board_trials"], policy["board_trial_limit"])
        self.assertLessEqual(policy["astar_expansions"], policy["astar_limit"])


if __name__ == "__main__":
    unittest.main()
