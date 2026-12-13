"""Behavior tests for affinity evidence and initial physical placement."""

import unittest
from unittest.mock import patch

from tools.benchmark_topology_builtins import chain, register_bank, ripple, shared_consumers
from verilog2tc import tc_topology_layout
from verilog2tc.tc_affinity import AffinityLevel, build_affinity_plan
from verilog2tc.tc_affinity_placement import (
    AffinityGeometry, affinity_metrics, escape_conflicts, propose_affinity_geometry,
)
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_layout_invariants import check_invariants, mandatory_failures
from verilog2tc.tc_provenance import OperationLowering
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology_layout import (
    _affinity_quality_acceptable, _label_wires, _locked_nodes, _route_metrics,
    _route_positions, _try_affinity_candidate, layout_topology,
)


def _constant_case(shared=False):
    graph = TCNetlist("constant")
    a = graph.cc_input(8, "a")
    const = graph.const(1, 8)
    sink = graph.add(a, const, 8)
    graph.cc_output(sink, 8, "sum")
    if shared:
        other = graph.sub(a, const, 8)
        graph.cc_output(other, 8, "difference")
    return graph, const, sink


class AffinityTests(unittest.TestCase):
    def test_exclusive_constant_generates_close_real_pin_geometry(self):
        graph, const, sink = _constant_case()
        plan = build_affinity_plan(graph, recognize(graph), AffinityLevel.E)
        positions = {0: (0, -16), const: (4, 20), sink: (24, 0), 3: (48, 0)}
        before = affinity_metrics(graph, plan, positions, {}, [])
        proposal = propose_affinity_geometry(graph, plan, positions, {})
        after = affinity_metrics(graph, plan, proposal.positions, proposal.rotations, [])
        self.assertEqual([change["component"] for change in proposal.changes], [const])
        self.assertLess(after["auxiliary_attachment_distance"], before["auxiliary_attachment_distance"])
        self.assertEqual(proposal.positions[sink], positions[sink])
        self.assertEqual(escape_conflicts(graph, plan, proposal.positions, proposal.rotations), [])

    def test_shared_constant_keeps_single_owner_without_exclusive_attachment(self):
        graph = TCNetlist("shared")
        a = graph.cc_input(8, "a")
        const = graph.const(3, 8)
        graph.cc_output(graph.add(a, const, 8), 8, "sum")
        graph.cc_output(graph.eq(a, const, 8), 1, "equal")
        plan = build_affinity_plan(graph, recognize(graph), AffinityLevel.E)
        groups = [group for group in plan.groups if const in group.movable]
        self.assertEqual([group.mode for group in groups], ["shared_auxiliary"])
        self.assertEqual(len(groups[0].members), 3)
        self.assertEqual(sum(edge["net"] == const for edge in plan.hyperedges), 1)

    def test_neg_add_uses_verified_lowering_and_closes_pin_distance(self):
        graph = TCNetlist("subtraction")
        a, b = (graph.cc_input(8, name) for name in ("a", "b"))
        neg = graph.neg(b, 8)
        add = graph.add(a, neg, 8)
        out = graph.cc_output(add, 8, "difference")
        for node in (neg, add):
            graph.provenance[node] = {"cell": "$sub0"}
        graph.lowering_operations["$sub0"] = OperationLowering(
            "top", "$sub0", "$sub", None, (), (), "fixture", (neg, add), (),
        )
        plan = build_affinity_plan(graph, recognize(graph), AffinityLevel.C)
        group, = plan.groups
        self.assertEqual(group.members, (neg, add))
        self.assertIn("lowering_provenance_affinity", group.sources)
        positions = {a: (0, -12), b: (0, 12), neg: (10, 20), add: (26, 0), out: (48, 0)}
        proposal = propose_affinity_geometry(graph, plan, positions, {})
        self.assertEqual(proposal.changes[0]["component"], neg)
        self.assertLess(proposal.changes[0]["access_cost"], proposal.changes[0]["initial_access_cost"])
        config = LayoutConfig()
        baseline_wires, _ = _route_positions(graph, positions, {}, config)
        baseline_wires = _label_wires(graph, positions, {}, baseline_wires)
        baseline = _route_metrics(graph, positions, {}, baseline_wires)
        routed, candidate = _try_affinity_candidate(
            graph, recognize(graph), config, plan, proposal, baseline,
        )
        self.assertTrue(candidate["accepted"])
        points, rotations, wires, _ = routed
        before = affinity_metrics(graph, plan, positions, {}, baseline_wires)
        after = affinity_metrics(graph, plan, points, rotations, wires)
        self.assertLess(after["local_dependency_wire_length"], before["local_dependency_wire_length"])
        self.assertEqual(after["local_dependency_wire_length"], 4)

    def test_shared_operands_and_common_sink_form_functional_group(self):
        graph = TCNetlist("logic")
        a, b = (graph.cc_input(1, name) for name in ("a", "b"))
        lhs, rhs = graph.and1(a, b), graph.or1(a, b)
        graph.cc_output(graph.xor1(lhs, rhs), 1, "out")
        plan = build_affinity_plan(graph, recognize(graph), AffinityLevel.D)
        group, = [item for item in plan.groups if item.mode == "functional"]
        self.assertEqual(group.members, (lhs, rhs))
        self.assertIn("shared_operand_affinity", group.sources)
        self.assertIn("common_sink_affinity", group.sources)
        self.assertEqual(group.labels, ("Bitwise",))

    def test_cross_instance_types_do_not_form_functional_group(self):
        graph = shared_consumers()
        for node in (3, 4, 5):
            graph.instance_paths[node] = (f"instance{node}",)
        plan = build_affinity_plan(graph, recognize(graph), AffinityLevel.E)
        self.assertFalse(any(group.mode == "functional" for group in plan.groups))

    def test_global_clock_stays_one_zero_weight_hyperedge(self):
        graph = TCNetlist("clock")
        clock = graph.cc_input(1, "clock")
        for bit in range(8):
            value = graph.cc_input(1, str(bit))
            graph.cc_output(graph.register(1, clock, value), 1, f"out{bit}")
        plan = build_affinity_plan(graph, recognize(graph), AffinityLevel.E)
        edge, = [edge for edge in plan.hyperedges if edge["net"] == clock]
        self.assertEqual(edge["weight"], 0)
        self.assertEqual(len(edge["sinks"]), 8)
        self.assertEqual(plan.groups, ())

    def test_joint_pin_escape_rejects_distinct_nets_on_same_track(self):
        graph = TCNetlist("capacity")
        a, b = (graph.cc_input(1, name) for name in ("a", "b"))
        not_a, not_b = graph.not1(a), graph.not1(b)
        graph.cc_output(not_a, 1, "out_a")
        graph.cc_output(not_b, 1, "out_b")
        plan = build_affinity_plan(graph, recognize(graph), AffinityLevel.E)
        # The facing outputs leave one empty tile between two different nets.
        positions = {a: (-24, 0), b: (-24, 16), not_a: (0, 0), not_b: (6, 0),
                     4: (24, 0), 5: (24, 16)}
        rotations = {not_b: 2}
        self.assertEqual(escape_conflicts(graph, plan, positions, rotations, joint=False), [])
        self.assertIn(("pin_escape_capacity", not_b, (3, 0)),
                      escape_conflicts(graph, plan, positions, rotations))
        blocked = positions | {not_b: (5, 0)}
        self.assertIn(("blocked_pin_escape", not_b, (2, 0)),
                      escape_conflicts(graph, plan, blocked, rotations, joint=False))
        proposal = AffinityGeometry(positions, rotations, [])
        with patch("verilog2tc.tc_topology_layout._route_positions") as route:
            result, record = _try_affinity_candidate(
                graph, recognize(graph), LayoutConfig(), plan, proposal, {},
            )
        self.assertIsNone(result)
        self.assertIn("Joint pin escape", record["reason"])
        route.assert_not_called()

    def test_register_bank_applies_attachment_as_one_template(self):
        graph = register_bank()
        recognition = recognize(graph)
        plan = build_affinity_plan(graph, recognition, AffinityLevel.E, _locked_nodes(recognition))
        group, = [group for group in plan.groups if group.mode == "bank_attach"]
        self.assertEqual(len(group.movable), 8)
        self.assertIn("uniform_pitch", group.hard_constraints)
        baseline = layout_topology(graph, _affinity_level=AffinityLevel.A)
        proposal = propose_affinity_geometry(graph, plan, baseline.positions, baseline.rotations)
        for node in _locked_nodes(recognition):
            self.assertEqual(proposal.positions[node], baseline.positions[node])
        self.assertFalse(mandatory_failures(check_invariants(graph, recognition, proposal.positions)))

    def test_carry_geometry_is_owned_by_the_rigid_structure(self):
        graph = ripple(3)
        recognition = recognize(graph)
        locked = _locked_nodes(recognition)
        self.assertTrue(locked)
        original = layout_topology(graph, _affinity_level=AffinityLevel.A)
        plan = build_affinity_plan(graph, recognition, AffinityLevel.E, locked)
        proposal = propose_affinity_geometry(graph, plan, original.positions, original.rotations)
        self.assertEqual({node: proposal.positions[node] for node in locked},
                         {node: original.positions[node] for node in locked})
        self.assertFalse(mandatory_failures(check_invariants(graph, recognition, proposal.positions)))

    def test_verified_repeat_keeps_each_slice_shape(self):
        graph = TCNetlist("repeat")
        data = graph.cc_input(1, "data")
        select = graph.cc_input(1, "select")
        for index in range(3):
            inv = graph.not1(data)
            masked = graph.and1(inv, select)
            graph.instance_paths[inv] = graph.instance_paths[masked] = (f"lanes[{index}]",)
            graph.cc_output(masked, 1, f"y{index}")
        recognition = recognize(graph)
        self.assertTrue(any(item.kind == "repeat" for item in recognition.structures))
        baseline = layout_topology(graph, _affinity_level=AffinityLevel.A)
        actual = layout_topology(graph)
        locked = _locked_nodes(recognition)
        self.assertTrue(locked)
        self.assertEqual({node: actual.positions[node] for node in locked},
                         {node: baseline.positions[node] for node in locked})
        self.assertFalse(mandatory_failures(check_invariants(graph, recognition, actual.positions)))

    def test_bank_commits_initial_geometry_without_more_maze_trials(self):
        graph = register_bank()
        with patch.object(tc_topology_layout, "_route_positions",
                          wraps=tc_topology_layout._route_positions) as attempts:
            baseline = layout_topology(graph, _affinity_level=AffinityLevel.A)
            baseline_trials = attempts.call_count
            attempts.reset_mock()
            actual = layout_topology(graph)
            self.assertLessEqual(attempts.call_count, baseline_trials)
        self.assertEqual(actual.trace["affinity"]["metrics"]["accepted_affinity_candidate_count"], 1)
        self.assertLess(actual.metrics["wire_length"], baseline.metrics["wire_length"])
        self.assertTrue(any("affinity:bank_attach" in reason for decision in actual.trace["spacing"]["decisions"]
                            for reason in decision["reasons"]))

    def test_changing_affinity_changes_actual_initial_coordinates(self):
        graph, const, sink = _constant_case()
        recognition = recognize(graph)
        positions = {0: (0, -16), const: (4, 20), sink: (24, 0), 3: (48, 0)}
        baseline = propose_affinity_geometry(
            graph, build_affinity_plan(graph, recognition, AffinityLevel.A), positions, {},
        )
        candidate = propose_affinity_geometry(
            graph, build_affinity_plan(graph, recognition, AffinityLevel.B), positions, {},
        )
        self.assertEqual(baseline.positions, positions)
        self.assertNotEqual(candidate.positions[const], baseline.positions[const])

    def test_crossing_gain_does_not_override_area_length_or_turns(self):
        baseline = {"area": 100, "wire_length": 100, "wire_bends": 10, "wire_crossings": 20}
        for key, bad in (("area", 106), ("wire_length", 106), ("wire_bends", 13)):
            with self.subTest(key=key):
                self.assertFalse(_affinity_quality_acceptable(
                    baseline, baseline | {"wire_crossings": 0, key: bad},
                ))

    def test_unroutable_initial_geometry_preserves_stage2_channel_fallback(self):
        graph = chain()
        for level in (AffinityLevel.A, AffinityLevel.E):
            with self.subTest(level=level):
                with patch.object(tc_topology_layout, "_route_positions",
                                  side_effect=tc_topology_layout.TopologyRouteFailure((0,))):
                    result = layout_topology(graph, _affinity_level=level)
                self.assertEqual(result.trace["final_route_mode"], "channels")
                self.assertTrue(result.trace["topology_channel_fallback"])
                self.assertTrue(result.wires)

    def test_failed_trials_return_baseline_without_mutating_geometry_or_route(self):
        graph = shared_consumers()
        baseline = layout_topology(graph, _affinity_level=AffinityLevel.A)
        with patch("verilog2tc.tc_topology_layout._try_affinity_candidate",
                   return_value=(None, {"accepted": False, "reason": "injected"})) as attempt:
            actual = layout_topology(graph)
        attempt.assert_called_once()
        self.assertEqual(actual.positions, baseline.positions)
        self.assertEqual(actual.rotations, baseline.rotations)
        self.assertEqual(actual.wires, baseline.wires)


if __name__ == "__main__":
    unittest.main()
