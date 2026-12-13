import unittest

from tools.benchmark_topology_builtins import DESIGNS
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_floorplan import plan
from verilog2tc.tc_network_topology import analyze_network_topology
from verilog2tc.tc_layout_invariants import check_invariants, mandatory_failures
from verilog2tc.tc_pattern_geometry import (
    apply_structure_aware_geometry,
    extract_rigid_geometry_scopes,
)
from verilog2tc.tc_spacing import SpacingPlan
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tc_topology_layout import (
    _copy_rigid_shapes,
    layout_topology,
    materialize_floorplan,
)


class PatternGeometryTests(unittest.TestCase):
    def test_register_bank_uses_one_shared_pitch_for_all_intervals(self):
        graph = DESIGNS["register_bank"]()
        recognition = recognize(graph)
        scopes = extract_rigid_geometry_scopes(recognition)
        bank = next(scope for scope in scopes if "register_bank" in scope.relations)
        positions = {
            bank.members[index]: (index*8, 0)
            for index in range(len(bank.members))
        }
        positions[bank.members[2]] = (20, 0)
        before = dict(positions)
        updated, records = apply_structure_aware_geometry(positions, [bank])
        pitches = [
            updated[b][0]-updated[a][0]
            for a, b in zip(bank.members, bank.members[1:])
        ]

        self.assertEqual(len(set(pitches)), 1)
        self.assertNotEqual(before, updated)
        self.assertEqual(records[0]["scope"], "shared_pitch")
        self.assertTrue(records[0]["changed_members"])

    def test_replicated_carry_geometry_updates_all_slices_but_not_unrelated_node(self):
        graph = DESIGNS["ripple4"]()
        recognition = recognize(graph)
        scopes = extract_rigid_geometry_scopes(recognition)
        carry = next(scope for scope in scopes if "carry_chain" in scope.relations)
        positions = {}
        for group_index, group in enumerate(carry.groups):
            for node_index, node in enumerate(group):
                positions[node] = (
                    group_index*20 + node_index,
                    group_index*4 + (node_index % 2)*2,
                )
        unrelated = next(
            n for n in range(len(graph.nodes))
            if n not in {x for g in carry.groups for x in g}
        )
        positions[unrelated] = (99, 99)
        before_unrelated = positions[unrelated]
        updated, records = apply_structure_aware_geometry(positions, [carry])

        shapes = []
        for group in carry.groups:
            bx, by = updated[group[0]]
            shapes.append(tuple(
                (updated[node][0]-bx, updated[node][1]-by)
                for node in group
            ))
        self.assertEqual(len(set(shapes)), 1)
        self.assertEqual(updated[unrelated], before_unrelated)
        self.assertEqual(records[0]["scope"], "replicated_geometry")

    def test_local_congestion_updates_shared_pitch_without_touching_other_scopes(self):
        graph = DESIGNS["register_bank"]()
        recognition = recognize(graph)
        topology = analyze_network_topology(
            graph, analyze_nets(graph), recognition
        )
        config = ConfigResolver.resolve(mode="topology").config
        floorplan = plan(
            graph, recognition, config, orientation="wide", compact=True
        )
        scopes = extract_rigid_geometry_scopes(recognition)
        spacing = SpacingPlan(config.geometry)
        spacing.seed_floorplan(
            graph, floorplan, topology, geometry_scopes=scopes
        )
        before = {
            (item.axis, item.boundary): (item.actual, item.scope_id)
            for item in spacing.snapshot()
        }
        shared = [
            item for item in spacing.snapshot()
            if item.scope == "shared_pitch"
        ]
        independent = [
            item for item in spacing.snapshot()
            if item.scope == "independent" and item.actual > item.minimum
        ]

        self.assertGreaterEqual(len(shared), 2)
        self.assertTrue(independent)
        spacing.expand(
            shared[0].axis, shared[0].boundary, 2, "local congestion"
        )
        for item in spacing.snapshot():
            key = item.axis, item.boundary
            old_actual, old_scope_id = before[key]
            if old_scope_id == shared[0].scope_id:
                self.assertEqual(item.actual, old_actual + 2)
            else:
                self.assertEqual(item.actual, old_actual)

        positions = materialize_floorplan(
            graph, floorplan, topology, spacing=spacing
        )
        positions = _copy_rigid_shapes(graph, positions, recognition)
        positions, records = apply_structure_aware_geometry(
            positions, scopes
        )
        self.assertEqual(
            mandatory_failures(
                check_invariants(graph, recognition, positions)
            ),
            [],
        )
        bank = next(
            record for record in records
            if record["scope"] == "shared_pitch"
        )
        bank_positions = sorted(
            bank["after"].items(), key=lambda item: item[1][1]
        )
        pitches = [
            right[1][1] - left[1][1]
            for left, right in zip(
                bank_positions, bank_positions[1:]
            )
        ]
        self.assertEqual(len(set(pitches)), 1)

        control = shared[0]
        self.assertTrue(spacing.contract(
            control.axis, control.boundary, control.minimum,
            "local demand removed",
        ))
        self.assertEqual(
            {
                item.actual for item in spacing.snapshot()
                if item.scope_id == control.scope_id
            },
            {control.minimum},
        )

    def test_adaptive_register_bank_constraint_remains_mandatory_and_completes(self):
        graph = DESIGNS["register_bank"]()
        config = ConfigResolver.resolve(mode="topology").config
        result = layout_topology(graph, config, max_expansions=4000)
        recognition = recognize(graph)
        failures = mandatory_failures(
            check_invariants(graph, recognition, result.positions)
        )

        self.assertEqual(failures, [])
        self.assertTrue(result.trace["geometry_variables"])
        self.assertIn(
            "shared_pitch",
            {entry["scope"] for entry in result.trace["geometry_variables"]},
        )
        self.assertTrue(any(
            entry["scope"] == "shared_pitch"
            for entry in result.trace["spacing"]["decisions"]
        ))

    def test_adaptive_carry_chain_geometry_remains_mandatory_and_completes(self):
        graph = DESIGNS["ripple4"]()
        config = ConfigResolver.resolve(mode="topology").config
        result = layout_topology(graph, config, max_expansions=4000)
        recognition = recognize(graph)
        failures = mandatory_failures(
            check_invariants(graph, recognition, result.positions)
        )

        self.assertEqual(failures, [])
        self.assertIn(
            "replicated_geometry",
            {entry["scope"] for entry in result.trace["geometry_variables"]},
        )
        self.assertTrue(any(
            entry["scope"] == "replicated_geometry"
            for entry in result.trace["spacing"]["decisions"]
        ))

    def test_unseen_three_bit_carry_chain_uses_replicated_geometry(self):
        graph = TCNetlist("new_ripple3_fixture")
        a, b = (graph.cc_input(3, label) for label in ("a", "b"))
        carry = graph.cc_input(1, "carry_in")
        result_bits = []
        for bit in range(3):
            lhs, rhs = graph.slice(a, bit, 1), graph.slice(b, bit, 1)
            propagate = graph.xor1(lhs, rhs)
            result_bits.append(graph.xor1(propagate, carry))
            carry = graph.or1(
                graph.and1(lhs, rhs),
                graph.and1(propagate, carry),
            )
        graph.cc_output(graph.concat_many(result_bits), 3, "sum")
        graph.cc_output(carry, 1, "carry")
        result = layout_topology(
            graph, ConfigResolver.resolve(mode="topology").config,
            max_expansions=4000,
        )

        self.assertTrue(any(
            entry["scope"] == "replicated_geometry"
            for entry in result.trace["geometry_variables"]
        ))


if __name__ == "__main__":
    unittest.main()
