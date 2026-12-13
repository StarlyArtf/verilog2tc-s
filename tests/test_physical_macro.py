import unittest
from unittest.mock import patch

from tools.benchmark_topology_builtins import chain, register_bank, ripple
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_macro_experiment import (
    MacroLevel, MacroRouter, _accept, _read_placement, _seed_complete, run_macro_layout,
    trial_geometry_key,
)
from verilog2tc.tc_macro_placement import MacroProposal
from verilog2tc.tc_physical_geometry import capture_geometry, pin_diagnostics
from verilog2tc.tc_physical_macro import (
    PhysicalMacro, PhysicalMacroVariant, Transform, build_macro_tree, flatten_variant,
    net_partition, snapshot_variant,
)
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology import analyze_nets


def _baseline(graph):
    blob, _ = route_and_emit(graph, layout="topology", verbose=False)
    return parse_circuit_bytes(blob, legacy_fallback=False)


def _dependency():
    graph = TCNetlist("macro_pair")
    a, b = [graph.cc_input(8, name) for name in ("a", "b")]
    neg = graph.neg(b, 8)
    result = graph.add(a, neg, 8)
    graph.cc_output(result, 8, "out")
    return graph, neg, result


class PhysicalMacroTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.graph, cls.neg, cls.add = _dependency()
        cls.board = _baseline(cls.graph)
        cls.recognition = recognize(cls.graph)

    def test_native_leaf_and_legitimate_rotation(self):
        primitive = PhysicalMacro("leaf", "primitive", frozenset({0}))
        variant = PhysicalMacroVariant("leaf", primitive, ((0, (1, 2), 3),))
        positions, rotations, wires = flatten_variant(variant, Transform((4, 5), 1))
        self.assertEqual(positions, {0: (2, 6)})
        self.assertEqual(rotations, {0: 0})
        self.assertEqual(wires, [])

    def test_unsupported_rotations_are_rejected(self):
        for angle in (-1, 4, "mirror"):
            with self.subTest(angle=angle), self.assertRaises(ValueError):
                Transform(rotation=angle)

    def test_sibling_leaves_must_not_overlap(self):
        leaf = PhysicalMacro("leaf", "primitive", frozenset({0}))
        with self.assertRaisesRegex(ValueError, "partition"):
            PhysicalMacro("parent", "pair", leaf.leaves, (leaf, leaf))

    def test_cyclic_variant_is_rejected(self):
        leaf = PhysicalMacro("leaf", "primitive", frozenset({0}))
        variant = PhysicalMacroVariant("leaf", leaf)
        object.__setattr__(variant, "children", ((variant, Transform()),))
        with self.assertRaisesRegex(ValueError, "Cyclic"):
            flatten_variant(variant)

    def test_duplicate_segments_are_rejected(self):
        leaf = PhysicalMacro("leaf", "primitive", frozenset({0}))
        route = (0, ((1, 0), (2, 0)))
        variant = PhysicalMacroVariant("leaf", leaf, ((0, (0, 0), 0),), routes=(route, route))
        with self.assertRaisesRegex(ValueError, "Repeated"):
            flatten_variant(variant)

    def test_transform_composition_moves_child_route_and_leaf(self):
        leaf = PhysicalMacro("leaf", "primitive", frozenset({0}))
        parent = PhysicalMacro("parent", "pair", leaf.leaves, (leaf,))
        child = PhysicalMacroVariant("leaf", leaf, ((0, (1, 2), 0),),
                                     routes=((0, ((2, 1), (4, 1))),))
        first, second = Transform((4, 5), 1), Transform((-3, 7), 3)
        variant = PhysicalMacroVariant("parent", parent, children=((child, second),))
        self.assertEqual(flatten_variant(variant, first), flatten_variant(child, first.compose(second)))
        self.assertNotEqual(flatten_variant(variant, first)[2][0]["start"], (2, 1))

    def test_neg_add_owns_internal_connection_but_not_shared_input(self):
        graph = self.graph
        root = build_macro_tree(graph, self.recognition)
        pair = next(child for child in root.children if child.kind == "strong")
        internal, boundary = net_partition(pair, analyze_nets(graph))
        self.assertEqual(pair.leaves, {self.neg, self.add})
        self.assertEqual(internal, {self.neg})
        self.assertTrue({0, 1, self.add} <= boundary)
        xy, rot, wires = _read_placement(graph, self.board)
        macro, pose = snapshot_variant(graph, root, xy, rot, wires)
        flat_xy, flat_rot, flat_wires = flatten_variant(macro, pose)
        self.assertEqual((flat_xy, flat_rot), (xy, rot))
        self.assertEqual({w["net_id"] for w in flat_wires}, {w["net_id"] for w in wires})
        geometry = next(item for item, _ in macro.children if item.id == pair.id)
        self.assertEqual({net for net, _ in geometry.routes}, {self.neg})
        self.assertEqual(geometry.state, "fully_routed")
        self.assertTrue(all(port.internal_pins for port in geometry.ports))

    def test_missing_internal_route_is_an_obligation(self):
        graph = self.graph
        root = build_macro_tree(graph, self.recognition)
        xy, rot, wires = _read_placement(graph, self.board)
        variant, _ = snapshot_variant(graph, root, xy, rot,
                                      [wire for wire in wires if wire["net_id"] != self.neg])
        self.assertNotEqual(variant.state, "fully_routed")
        self.assertIn(self.neg, variant.obligations)
        pair = next(item for item, _ in variant.children if item.macro.kind == "strong")
        self.assertNotEqual(pair.state, "fully_routed")

    def test_constant_and_consumer_form_attach_without_duplication(self):
        graph = TCNetlist("constant")
        port = graph.cc_input(8, "a")
        const = graph.const(3, 8)
        add = graph.add(port, const, 8)
        graph.cc_output(add, 8, "out")
        root = build_macro_tree(graph, recognize(graph))
        group = next(child for child in root.children if child.kind == "attach")
        self.assertEqual(group.leaves, {const, add})
        self.assertEqual(net_partition(group, analyze_nets(graph))[0], {const})
        self.assertEqual(sum(len(child.leaves) for child in root.children), len(graph.nodes))

    def test_same_track_contenders_are_identified_by_net_and_pin(self):
        graph = TCNetlist("access")
        a, b = (graph.cc_input(1, name) for name in ("a", "b"))
        lhs, rhs = graph.not1(a), graph.not1(b)
        graph.cc_output(lhs, 1, "l")
        graph.cc_output(rhs, 1, "r")
        positions = {a: (-24, 0), b: (-24, 16), lhs: (0, 0), rhs: (6, 0),
                     4: (24, 0), 5: (24, 16)}
        contract = capture_geometry(graph, positions, {rhs: 2}, [])
        self.assertEqual({item["net_id"] for item in pin_diagnostics(contract, "c", "s")
                          if item["conflict_point"] == (3, 0)}, {lhs, rhs})

    def test_partially_accepted_seed_rolls_back_that_net(self):
        graph = self.graph
        positions, rotations, wires = _read_placement(graph, self.board)
        router = MacroRouter(graph, positions, rotations=rotations)
        wire = next(w for w in wires if w["net_id"] == self.neg)
        broken = dict(wire, points=(wire["points"][0], wire["points"][0]))
        self.assertFalse(_seed_complete(router, [wire, broken]))
        self.assertFalse(router.net_paths.get(self.neg))

    def test_historical_rigid_scopes_keep_invariants_in_export(self):
        for graph in (register_bank(), ripple(3)):
            with self.subTest(graph=graph.name):
                before = _baseline(graph)
                board, trace = run_macro_layout(graph, before, LayoutConfig(), MacroLevel.F)
                self.assertEqual(trace["flatten"]["netlist_mismatch_count"], 0)
                self.assertEqual(len(board["components"]), len(before["components"]))
                def scopes(item):
                    return list(item["spacing_scopes"]) + [scope for child in item["children"]
                                                            for scope in scopes(child)]
                self.assertTrue(any(scope["scope_id"] for scope in scopes(trace["hierarchy"])))

    def test_failure_does_not_mutate_cached_baseline_or_adopt(self):
        before = self.board
        from copy import deepcopy
        snapshot = deepcopy(before)
        with patch("verilog2tc.tc_macro_experiment._trial_route",
                   return_value=(None, 1, {"phase": "boundary_route", "failed_nets": (0,)})):
            result, trace = run_macro_layout(self.graph, before, LayoutConfig(), MacroLevel.F)
        self.assertEqual(before, snapshot)
        self.assertEqual(result, snapshot)
        self.assertIsNone(trace["selected"])
        self.assertTrue(all(item["rolled_back"] for item in trace["candidates"]))

    def test_reproducible_budget_and_board(self):
        first, f = run_macro_layout(self.graph, self.board, LayoutConfig(), MacroLevel.F)
        second, s = run_macro_layout(self.graph, self.board, LayoutConfig(), MacroLevel.F)
        self.assertEqual(first, second)
        self.assertEqual(f["candidates"], s["candidates"])
        self.assertLessEqual(f["budget"]["board_trials"], f["budget"]["board_trials_limit"])
        self.assertEqual(f["budget"]["net_route_attempts"], s["budget"]["net_route_attempts"])

    def test_cache_distinguishes_physical_net_identity(self):
        xy, rot, wires = _read_placement(self.graph, self.board)
        proposal = MacroProposal("p", "scope", xy, rot, frozenset({self.neg}))
        fixed = {node: (point, rot[node]) for node, point in xy.items()}
        key = trial_geometry_key(self.graph, LayoutConfig(), proposal, wires, fixed)
        remapped = [{**wire, "net_id": wire["net_id"] + 1} for wire in wires]
        self.assertNotEqual(key, trial_geometry_key(self.graph, LayoutConfig(), proposal, remapped, fixed))

    def test_quality_protection_keeps_baseline(self):
        good = {"full_circuit_bbox_area": 100, "physical_wire_length": 50,
                "wire_turns": 10, "nonconnected_crossings": 10}
        self.assertFalse(_accept(good, good | {"nonconnected_crossings": 1, "physical_wire_length": 56}))

    def test_shared_high_fanout_clock_never_groups_independent_registers(self):
        graph = TCNetlist("clock_domain")
        clock = graph.cc_input(1, "clock")
        for index in range(12):
            data = graph.cc_input(1, f"data{index}")
            register = graph.register(1, clock, data)
            graph.cc_output(register, 1, f"q{index}")
        tree = build_macro_tree(graph, recognize(graph), depth=2)
        self.assertFalse(any(child.kind == "connected_region" for child in tree.children))
        self.assertEqual(sum(clock in child.leaves for child in tree.children), 1)

    def test_geometry_contract_phase_preserves_frozen_board(self):
        graph = chain()
        baseline = _baseline(graph)
        result, report = run_macro_layout(graph, baseline, LayoutConfig(), MacroLevel.B)
        self.assertEqual(result, baseline)
        self.assertEqual(report["budget"]["board_trials"], 0)
        self.assertTrue(report["pin_diagnostics"])


if __name__ == "__main__":
    unittest.main()
