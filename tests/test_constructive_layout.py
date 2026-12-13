import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from verilog2tc.tc_constructive import (
    PlacementState,
    construct_layout,
    evaluate_candidate,
    generate_pin_candidates,
)
from verilog2tc.tc_geometry import footprint
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_debug import write_debug
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_routing_skeleton import SchematicTrack
from verilog2tc.tc_structure import recognize
from tools.benchmark_topology_builtins import chain


class ConstructivePlacementTests(unittest.TestCase):
    def test_placed_output_pin_derives_direct_candidate(self):
        g = TCNetlist("pin_candidate")
        source = g.cc_input(1, "a")
        inverter = g.not1(source)
        g.cc_output(inverter, 1, "y")
        state = PlacementState(g)
        state.commit_place(source, (0, 0), 0)
        candidates = generate_pin_candidates(state, inverter)
        source_pin = footprint("cc_input", (0, 0)).output
        self.assertTrue(any(
            abs(pin[0]-source_pin[0]) + abs(pin[1]-source_pin[1]) == 1
            for candidate in candidates
            for pin in footprint(g.nodes[inverter]["kind"], candidate.position,
                                 candidate.rotation).inputs
        ))

    def test_rotated_alignment_is_generated_without_swapping_pins(self):
        g = TCNetlist("rotated_candidate")
        source = g.cc_input(1, "a")
        inverter = g.not1(source)
        g.cc_output(inverter, 1, "y")
        state = PlacementState(g)
        state.commit_place(source, (0, 0), 0)
        candidates = generate_pin_candidates(state, inverter)
        self.assertGreater(len({candidate.rotation for candidate in candidates}), 1)
        source_pin = footprint("cc_input", (0, 0)).output
        for candidate in candidates:
            shape = footprint(g.nodes[inverter]["kind"], candidate.position, candidate.rotation)
            self.assertEqual(len(shape.inputs), 1)
            pin = shape.inputs[0]
            self.assertTrue(abs(pin[0]-source_pin[0]) + abs(pin[1]-source_pin[1]) >= 1)

    def test_multi_pin_candidate_aligns_all_placed_connections(self):
        g = TCNetlist("multi_pin")
        a = g.cc_input(1, "a")
        b = g.cc_input(1, "b")
        gate = g.and1(a, b)
        g.cc_output(gate, 1, "y")
        state = PlacementState(g)
        state.commit_place(a, (0, 0), 0)
        state.commit_place(b, (0, 2), 0)
        candidates = generate_pin_candidates(state, gate)
        expected = ((4, 0), (4, 2))
        self.assertTrue(any(tuple(footprint("and_bit", c.position, c.rotation).inputs) == expected
                            for c in candidates))

    def test_candidate_transaction_rollback_leaves_no_ghost_state(self):
        g = TCNetlist("rollback")
        source = g.cc_input(1, "a")
        inverter = g.not1(source)
        g.cc_output(inverter, 1, "y")
        state = PlacementState(g)
        state.commit_place(source, (0, 0), 0)
        before = state.snapshot()
        candidate = generate_pin_candidates(state, inverter)[0]
        transaction = state.begin_transaction()
        self.assertTrue(transaction.place(inverter, candidate.position, candidate.rotation))
        self.assertTrue(transaction.route_incident(inverter))
        transaction.rollback()
        self.assertEqual(state.snapshot(), before)

    def test_planned_net_is_not_reported_as_trial_routed(self):
        g = TCNetlist("planned_track")
        source = g.cc_input(1, "a")
        inverter = g.not1(source)
        g.cc_output(inverter, 1, "y")
        plan = SimpleNamespace(
            tracks={
                source: SchematicTrack(
                    source, "test rail", True, 100, -10, 10, ()
                ),
            },
            allows=lambda *args: True,
        )
        state = PlacementState(g, plan=plan)
        self.assertTrue(state.commit_place(source, (0, 0), 0))
        transaction = state.begin_transaction()
        self.assertTrue(transaction.place(inverter, (10, 0), 0))

        self.assertFalse(transaction.route_incident(inverter))

    def test_failed_incident_route_candidate_is_rejected(self):
        g = TCNetlist("failed_trial")
        source = g.cc_input(1, "a")
        inverter = g.not1(source)
        g.cc_output(inverter, 1, "y")
        state = PlacementState(g)
        self.assertTrue(state.commit_place(source, (0, 0), 0))
        candidate = generate_pin_candidates(state, inverter)[0]

        with patch.object(
            type(state.begin_transaction()),
            "_route_pair",
            return_value=None,
        ):
            result = evaluate_candidate(state, inverter, candidate)

        self.assertIsNone(result)

    def test_small_constructive_layout_returns_complete_real_geometry(self):
        g = TCNetlist("constructive_small")
        a = g.cc_input(1, "a")
        b = g.cc_input(1, "b")
        first = g.and1(a, b)
        second = g.or1(a, b)
        result = g.xor1(first, second)
        g.cc_output(result, 1, "y")
        layout = construct_layout(g, beam_width=4)
        self.assertCountEqual(layout.positions, range(len(g.nodes)))
        self.assertEqual(layout.fallback_components, 0)
        self.assertTrue(layout.wires)
        self.assertTrue(layout.decisions)

    def test_recovery_reports_components_actually_placed_at_reserved_seeds(self):
        layout = construct_layout(
            chain(), beam_width=1, max_expansions=1, allow_recovery=True,
        )
        recovered = [
            decision for decision in layout.decisions
            if decision.get("reason") == "reserved fallback geometry"
        ]
        self.assertGreater(layout.fallback_components, 0)
        self.assertEqual(layout.fallback_components, len(recovered))
        self.assertEqual(
            layout.trace["fallback_components"], layout.fallback_components,
        )
        self.assertEqual(
            layout.trace["fallback_component_ids"],
            sorted(decision["component_id"] for decision in recovered),
        )

    def test_constructive_mode_exports_validation_ready_circuit_data(self):
        g = TCNetlist("constructive_export")
        a = g.cc_input(1, "a")
        b = g.cc_input(1, "b")
        result = g.xor1(g.and1(a, b), g.or1(a, b))
        g.cc_output(result, 1, "y")
        debug = {}
        blob, stats = route_and_emit(
            g, layout="constructive", verbose=False, config=None, debug=debug,
        )
        self.assertEqual(stats["layout"], "constructive-beam")
        self.assertTrue(blob)
        self.assertEqual(debug["metrics"]["unconnected_pins"], 0)
        self.assertTrue(debug["constructive"]["decisions"])
        with TemporaryDirectory() as scratch:
            directory = Path(scratch)
            write_debug(directory, debug, g, layout=True, routing=True, svg=True)
            expected = {
                "placement_decisions.json",
                "constructive_trace.json",
                "stage_anchors.svg",
                "stage_frontier.svg",
                "stage_constructive.svg",
                "stage_trial_routing.svg",
                "stage_final_routed.svg",
            }
            self.assertTrue(expected <= {path.name for path in directory.iterdir()})

    def test_constructive_carry_chain_reuses_one_slice_geometry(self):
        g = TCNetlist("constructive_ripple")
        a = g.cc_input(3, "a")
        b = g.cc_input(3, "b")
        carry = g.cc_input(1, "carry_in")
        total = []
        for bit in range(3):
            lhs = g.slice(a, bit, 1)
            rhs = g.slice(b, bit, 1)
            propagate = g.xor1(lhs, rhs)
            total.append(g.xor1(propagate, carry))
            carry = g.or1(g.and1(lhs, rhs), g.and1(propagate, carry))
        g.cc_output(g.concat_many(total), 3, "sum")
        g.cc_output(carry, 1, "carry")
        layout = construct_layout(g, beam_width=4, max_expansions=12000)
        found = recognize(g)
        chain = next(s for s in found.structures if s.kind == "carry_chain")
        shapes = []
        for nodes in chain.hints["slices"]:
            base = layout.positions[nodes[0]]
            shapes.append(tuple((layout.positions[node][0]-base[0],
                                 layout.positions[node][1]-base[1]) for node in nodes))
        self.assertEqual(len(set(shapes)), 1)

    def test_constructive_register_bank_keeps_uniform_pitch(self):
        g = TCNetlist("constructive_bank")
        enable = g.cc_input(1, "enable")
        data = g.cc_input(4, "data")
        registers = []
        for bit in range(4):
            register = g.register(1, enable, g.slice(data, bit, 1))
            g.instance_paths[register] = (f"registers[{bit}]",)
            registers.append(register)
            g.cc_output(register, 1, f"q{bit}")
        layout = construct_layout(g, beam_width=4, max_expansions=12000)
        positions = [layout.positions[node] for node in registers]
        pitches = [(b[0]-a[0], b[1]-a[1]) for a, b in zip(positions, positions[1:])]
        self.assertEqual(len(set(pitches)), 1)

    def test_constructive_budget_exhaustion_is_explicit(self):
        g = TCNetlist("budget")
        a = g.cc_input(1, "a")
        b = g.cc_input(1, "b")
        for index in range(6):
            node = g.xor1(a if index % 2 == 0 else b, g.not1(a))
            g.cc_output(node, 1, f"y{index}")
        with self.assertRaisesRegex(RuntimeError, "exhausted"):
            construct_layout(g, beam_width=1, max_expansions=1,
                             allow_recovery=False)


if __name__ == "__main__":
    unittest.main()
