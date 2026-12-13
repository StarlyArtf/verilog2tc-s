"""Stage 2 roles, variant geometry and pre-routing guards."""

import unittest
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

from tools.benchmark_topology_builtins import chain, register_bank, ripple
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_geometry import footprint
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_layout_invariants import check_invariants, mandatory_failures
from verilog2tc.tc_network_topology import analyze_network_topology
from verilog2tc.tc_pattern_geometry import apply_structure_aware_geometry, extract_rigid_geometry_scopes
from verilog2tc.tc_pattern_layout import PatternCandidate, generate_pattern_candidates
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology_layout import _apply_local_pattern_candidates, _chain_variant, layout_topology
from verilog2tc.tc_topology_patterns import extract_topology_patterns
from verilog2tc.tc_validation import validate_layout


def patterns(graph, recognition):
    topology = analyze_network_topology(graph, recognition.nets, recognition)
    return extract_topology_patterns(graph, recognition, topology)


class RoleTests(unittest.TestCase):
    def setUp(self):
        self.g = TCNetlist("anonymous")
        self.a = self.g.cc_input(8, "u")
        self.b = self.g.cc_input(8, "v")

    def check_adapter(self, source, adapter):
        original = deepcopy(self.g.nodes)
        r = recognize(self.g)
        self.assertEqual(r.roles[source], "compute")
        self.assertEqual(r.roles[adapter], "width_adapter")
        ps = patterns(self.g, r)
        self.assertTrue(any(p.kind == "attach" and p.nodes == (adapter, source)
                            and p.anchor_nodes == (source,) for p in ps))
        self.assertFalse(any(p.kind == "chain" and adapter in p.nodes
                             or p.kind == "join" and adapter in p.anchor_nodes for p in ps))
        self.assertEqual(self.g.nodes, original)
        self.assertEqual(sorted(r.root.leaf_nodes()), list(range(len(original))))

    def test_comparison_zero_padding_and_selection_roundtrip(self):
        g = self.g
        cmp = g.ltu(self.a, self.b, 8)
        padded = g.concat2(cmp, g.const(0, 7))
        mux = g.mux(g.cc_input(1, "s"), padded, self.b, 8)
        g.cc_output(mux, 8, "out")
        self.check_adapter(cmp, padded)
        self.assertEqual(recognize(g).roles[mux], "select")
        blob, stats = route_and_emit(g, layout="topology", verbose=False)
        self.assertTrue(stats["layout"].startswith("topology"))
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        validate_layout(g, board)
        collision = deepcopy(board)
        collision["components"][padded]["pos"] = collision["components"][cmp]["pos"]
        with self.assertRaises((AssertionError, ValueError)):
            validate_layout(g, collision)
        board["components"][padded]["word_size"] -= 1
        with self.assertRaises((AssertionError, ValueError)):
            validate_layout(g, board)

    def test_arithmetic_extension(self):
        g = self.g
        total = g.add(self.a, self.b, 8)
        padded = g.concat2(total, g.const(0, 8))
        g.cc_output(padded, 16, "y")
        self.check_adapter(total, padded)

    def test_arithmetic_slice(self):
        g = self.g
        total = g.add(self.a, self.b, 8)
        reduced = g.slice(total, 2, 4)
        g.cc_output(reduced, 4, "y")
        self.check_adapter(total, reduced)

    def test_independent_sources_join(self):
        g = self.g
        join = g.concat2(self.a, self.b)
        g.cc_output(join, 16, "out")
        r = recognize(g)
        self.assertEqual(r.roles[join], "interconnect")
        self.assertTrue(any(p.kind == "join" and p.anchor_nodes == (join,) for p in patterns(g, r)))
        self.assertFalse(any(s.kind == "attach" and s.nodes[0] == join for s in r.structures))

    def test_shared_slice_distribution(self):
        g = self.g
        src = g.slice(g.add(self.a, self.b, 8), 0, 4)
        for i in range(2):
            g.cc_output(g.inc(src, 4), 4, f"y{i}")
        r = recognize(g)
        self.assertTrue(any(p.kind == "fork" and src in p.nodes for p in patterns(g, r)))
        self.assertFalse(any(s.kind == "attach" and s.nodes[0] == src for s in r.structures))

    def test_shared_padding_does_not_turn_a_bus_into_an_attachment(self):
        g = self.g
        c = g.const(0, 8)
        lhs = g.concat2(g.neg(self.a, 8), c)
        rhs = g.concat2(g.neg(self.b, 8), c)
        joined = g.concat2(lhs, rhs)
        g.cc_output(joined, 32, "y")
        r = recognize(g)
        self.assertEqual(r.roles[c], "constant")
        self.assertEqual(r.roles[joined], "interconnect")
        owners = {s.nodes[0]: s.hints["anchor"] for s in r.structures if s.kind == "attach"}
        self.assertNotIn(c, owners)
        self.assertNotIn(joined, owners)
        self.assertEqual(owners[lhs], g.nodes[lhs]["inputs"][0])
        self.assertEqual(owners[rhs], g.nodes[rhs]["inputs"][0])

    def test_two_compute_stages(self):
        g = self.g
        first = g.add(self.a, self.b, 8)
        second = g.neg(first, 8)
        g.cc_output(second, 8, "out")
        r = recognize(g)
        item, = [p for p in patterns(g, r) if p.kind == "chain"]
        self.assertEqual(item.nodes, (first, second))
        self.assertEqual(item.hard_constraints, ("data_dependency",))


class GeometryTests(unittest.TestCase):
    def test_long_chain_real_pin_axes_and_fold(self):
        g = chain()
        r = recognize(g)
        ps = [p for p in patterns(g, r) if p.kind == "chain"]
        self.assertEqual(len(ps[0].nodes), 5)
        config = LayoutConfig()
        variants = generate_pattern_candidates(g, ps, {}, config)
        self.assertEqual({v.name for v in variants}, {
            "chain-horizontal", "chain-down", "chain-up", "chain-reverse", "chain-folded"})
        for v in variants:
            self.assertFalse(mandatory_failures(check_invariants(g, r, v.positions)))
            nodes = ps[0].nodes
            for a, b, (dx, dy) in zip(nodes[:-1], nodes[1:], v.metadata["local_axes"], strict=True):
                x, y = footprint(g.nodes[a]["kind"], v.positions[a], v.rotations[a]).output
                u, w = footprint(g.nodes[b]["kind"], v.positions[b], v.rotations[b]).inputs[0]
                self.assertGreater((u-x)*dx+(w-y)*dy, 0)
                self.assertEqual((u-x)*dy-(w-y)*dx, 0)
        fixed = replace(config, placement=replace(config.placement, allow_rotations=False))
        self.assertEqual(len(generate_pattern_candidates(g, ps, {}, fixed)), 1)
        trace = layout_topology(g, config).trace["local_pattern_layout"]
        accepted = {c["name"] for c in trace["candidates"] if c["accepted"]}
        self.assertTrue({"chain-reverse", "chain-up", "chain-folded"} <= accepted)

    def test_axes_bind_only_the_selected_variant(self):
        g = chain()
        r = recognize(g)
        p = next(p for p in patterns(g, r) if p.kind == "chain")
        down = _chain_variant(r, p, [(0, 1)]*(len(p.nodes)-1))
        points = {node: (0, -8*i) for i, node in enumerate(p.nodes)}
        self.assertFalse(mandatory_failures(check_invariants(g, r, points)))
        failure, = mandatory_failures(check_invariants(g, down, points))
        self.assertEqual(failure.name, "local_sequence")
        other = _chain_variant(r, p, [(0, -1)]*(len(p.nodes)-1))
        self.assertFalse(mandatory_failures(check_invariants(g, other, points)))

    def test_carry_order_and_slice_offsets(self):
        g = ripple()
        r = recognize(g)
        groups = next(s.hints["slices"] for s in r.structures if s.kind == "carry_chain")
        for dx, dy in ((0, -12), (12, 0), (-12, 0), (0, 12)):
            points = {n: (i*dx+j, i*dy) for i, row in enumerate(groups) for j, n in enumerate(row)}
            self.assertFalse(mandatory_failures(check_invariants(g, r, points)))
            swapped = dict(points)
            for a, b in zip(groups[1], groups[2], strict=True):
                swapped[a], swapped[b] = swapped[b], swapped[a]
            self.assertIn("carry_order", [c.name for c in mandatory_failures(check_invariants(g, r, swapped))])
            repaired, _ = apply_structure_aware_geometry(swapped, extract_rigid_geometry_scopes(r))
            self.assertEqual(repaired, points)
            points[groups[1][1]] = (99, 99)
            self.assertIn("equal_slice_geometry", [c.name for c in mandatory_failures(check_invariants(g, r, points))])

    def test_bank_invalid_trial_never_routes_and_pitch_repairs(self):
        g = register_bank()
        r = recognize(g)
        bank = next(s.nodes for s in r.structures if s.kind == "register_bank")
        self.assertTrue(all(r.roles[n] == "storage" for n in bank))
        points = {n: (8*i, 0) for i, n in enumerate(bank)}
        bad = {**points, bank[1]: (19, 0)}
        fixed, _ = apply_structure_aware_geometry(bad, extract_rigid_geometry_scopes(r))
        self.assertEqual(fixed, points)
        invalid = PatternCandidate("distorted", "bank", "repeat", bad, {}, "trial")
        with patch("verilog2tc.tc_topology_layout.generate_local_pattern_candidates", return_value=[invalid]), \
             patch("verilog2tc.tc_topology_layout._route_positions", side_effect=RuntimeError) as route:
            _, _, trace = _apply_local_pattern_candidates(g, r, (), points, {}, LayoutConfig(), ())
        self.assertEqual(route.call_count, 1)
        self.assertIn("uniform_pitch", trace["candidates"][0]["reason"])

    def test_repeat_preserves_normalized_shape(self):
        g = TCNetlist("replicas")
        points = {}
        for i in range(3):
            a = g.inc(g.cc_input(8, f"a{i}"), 8)
            b = g.neg(a, 8)
            g.instance_paths[a] = g.instance_paths[b] = (f"lane[{i}]",)
            g.cc_output(b, 8, f"y{i}")
            points[a], points[b] = (12*i, 0), (12*i, -8)
        r = recognize(g)
        self.assertFalse(mandatory_failures(check_invariants(g, r, points)))
        points[b] = (12*i+1, -8)
        self.assertIn("equal_instance_geometry", [c.name for c in mandatory_failures(check_invariants(g, r, points))])
