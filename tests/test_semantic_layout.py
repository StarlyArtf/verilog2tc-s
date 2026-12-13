from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_floorplan import plan
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_layout_debug import write_debug
from verilog2tc.tc_route import Candidate, _select_candidates, route_and_emit
from verilog2tc.tc_structure import recognize


def ripple(width):
    g = TCNetlist("ripple")
    a, b = [g.cc_input(width, label) for label in ("a", "b")]
    c = g.cc_input(1, "carry_in")
    bits = []
    for bit in range(width):
        lhs, rhs = g.slice(a, bit, 1), g.slice(b, bit, 1)
        p = g.xor1(lhs, rhs)
        bits.append(g.xor1(p, c))
        c = g.or1(g.and1(lhs, rhs), g.and1(p, c))
    g.cc_output(g.concat_many(bits), width, "sum")
    g.cc_output(c, 1, "carry")
    return g


def full_adder():
    g = TCNetlist("full_adder")
    a, b, carry_in = [g.cc_input(1, label) for label in ("a", "b", "carry_in")]
    propagate = g.xor1(a, b)
    generate = g.and1(a, b)
    total = g.xor1(propagate, carry_in)
    combine = g.and1(propagate, carry_in)
    carry_out = g.or1(generate, combine)
    return g


class SemanticLayoutTests(unittest.TestCase):
    def test_optional_refinement_failure_retains_complete_base_candidate(self):
        g = ripple(4)
        debug = {}
        with patch(
            "verilog2tc.tc_route.refine_channel_wires",
            side_effect=AssertionError("optional refinement failed"),
        ):
            blob, stats = route_and_emit(
                g, layout="semantic", verbose=False, debug=debug,
            )
        self.assertTrue(blob)
        self.assertFalse(any("+refine" in item["name"] for item in debug["candidates"]))
        refinement = [
            item for item in debug["search"]["rejections"]
            if item.get("stage") == "refinement"
        ]
        self.assertTrue(refinement)
        self.assertTrue(all(
            item["action"] == "retain_candidate" for item in refinement
        ))
        # Refinement failure must not consume spacing-recovery attempts.
        self.assertFalse(any(
            item.get("stage") == "routing" and item.get("attempt", 0) > 0
            for item in debug["search"]["rejections"]
        ))

    def test_semantic_selection_guards_against_area_blow_up(self):
        def candidate(name, score, width, height):
            return Candidate(name, {}, {}, {
                "width": width, "height": height, "wire_crossings": 0,
            }, {}, score)

        ordered = _select_candidates([
            candidate("semantic-wide", 0.50, 3400, 1400),
            candidate("semantic-wide+packed", 0.55, 1500, 650),
        ], "semantic")
        self.assertEqual(ordered[0].name, "semantic-wide+packed")

    def test_semantic_selection_rejects_mandatory_invariant_failure(self):
        def candidate(name, score, failures):
            return Candidate(name, {}, {}, {
                "width": 100, "height": 100, "wire_crossings": 0,
                "mandatory_invariant_failures": failures,
            }, {}, score)

        ordered = _select_candidates([
            candidate("semantic-wide", 0.10, 1),
            candidate("semantic-wide+packed", 0.50, 0),
        ], "semantic")
        self.assertEqual(ordered[0].name, "semantic-wide+packed")

    def test_chain_uses_direct_horizontal_connections(self):
        g = TCNetlist("chain")
        i = g.cc_input(1, "a")
        for _ in range(5):
            i = g.not1(i)
        g.cc_output(i, 1, "y")
        recognized = recognize(g)
        self.assertTrue(any(s.kind == "chain" and len(s.nodes) == 5 for s in recognized.structures))
        raw, _ = route_and_emit(g, layout="semantic", verbose=False)
        board = parse_circuit_bytes(raw)
        gates = [c["pos"] for c in board["components"] if c["kind"] == "not_bit"]
        self.assertEqual(len({y for _, y in gates}), 1)
        self.assertEqual(gates, sorted(gates))
        self.assertTrue(all(w["start"][1] == w["end"][1] for w in board["wires"]))

    def test_expanding_carry_chain_keeps_real_bit_slices(self):
        for width in (4, 8, 16):
            with self.subTest(width=width):
                g = ripple(width)
                found = recognize(g)
                counts = Counter(s.kind for s in found.structures)
                self.assertEqual(counts["bit_slice"], width)
                chain = next(s for s in found.structures if s.kind == "carry_chain")
                self.assertEqual(len(chain.nodes), 5 * width)
                self.assertCountEqual(found.root.leaf_nodes(), range(len(g.nodes)))

    def test_full_adder_is_one_local_functional_slice(self):
        g = full_adder()
        found = recognize(g)
        slices = [s for s in found.structures if s.kind == "bit_slice"]
        self.assertEqual(len(slices), 1)
        self.assertEqual(len(slices[0].nodes), 5)
        floorplan = plan(g, found, LayoutConfig(), orientation="wide")
        self.assertCountEqual(floorplan.slots, range(len(g.nodes)))

    def test_eight_to_one_mux_uses_tree_geometry(self):
        g = TCNetlist("mux8")
        data = [g.cc_input(8, f"d{index}") for index in range(8)]
        selects = [g.cc_input(1, f"s{index}") for index in range(3)]
        low = [g.mux(selects[0], data[index], data[index + 1], 8)
               for index in range(0, 8, 2)]
        middle = [g.mux(selects[1], low[index], low[index + 1], 8)
                  for index in range(0, 4, 2)]
        root = g.mux(selects[2], middle[0], middle[1], 8)
        g.cc_output(root, 8, "selected")
        found = recognize(g)
        tree = next(s for s in found.structures if s.kind == "mux_tree")
        self.assertEqual(len(tree.nodes), 7)
        floorplan = plan(g, found, LayoutConfig(), orientation="wide")
        self.assertGreater(floorplan.slots[root][0],
                           max(floorplan.slots[node][0] for node in tree.nodes if node != root))

    def test_macro_levels_follow_real_data_net_connections(self):
        g = TCNetlist("macro_connectivity")
        a = g.cc_input(8, "a")
        b = g.cc_input(8, "b")
        select = g.cc_input(2, "select")
        add = g.add(a, b, 8)
        xor = g.xorw(a, b, 8)
        and_word = g.andw(a, b, 8)
        first = g.mux(g.slice(select, 0, 1), add, xor, 8)
        second = g.mux(g.slice(select, 1, 1), first, and_word, 8)
        g.cc_output(second, 8, "result")
        floorplan = plan(g, recognize(g), LayoutConfig(), orientation="wide")
        guide = next(guide for guide in floorplan.guides
                     if guide["kind"] == "macro_connectivity")
        level = {index: position for position, stage in enumerate(guide["levels"])
                 for index in stage}
        data_edges = [edge for edge in guide["edges"] if edge["role"] == "DATA"]
        self.assertTrue(data_edges)
        self.assertTrue(all(level[edge["source"]] < level[edge["target"]]
                            for edge in data_edges))

    def test_floorplan_records_routing_skeleton_from_real_nets(self):
        g = ripple(4)
        found = recognize(g)
        floorplan = plan(g, found, LayoutConfig(), orientation="wide")
        skeleton = next(guide for guide in floorplan.guides
                        if guide["kind"] == "routing_skeleton")
        self.assertTrue(skeleton["main_datapath"])
        self.assertTrue(set(skeleton["all_net_ids"]) <= set(found.nets))

    def test_register_bank_groups_distinct_data_bits_by_storage_family(self):
        g = TCNetlist("bank")
        enable = g.cc_input(1, "write_enable")
        data = g.cc_input(8, "write_data")
        registers = []
        for bit in range(8):
            register = g.register(1, enable, g.slice(data, bit, 1))
            g.instance_paths[register] = (f"registers[{bit}]",)
            registers.append(register)
            g.cc_output(register, 1, f"q{bit}")
        found = recognize(g)
        bank = next(s for s in found.structures if s.kind == "register_bank")
        self.assertEqual(bank.nodes, tuple(registers))
        self.assertEqual(bank.constraints[:2], ("equal_pitch", "bus_spine"))

    def test_register_bank_keeps_bits_with_individually_gated_writes(self):
        g = TCNetlist("individual_write_enables")
        enables = g.cc_input(8, "write_enables")
        data = g.cc_input(8, "write_data")
        registers = []
        for bit in range(8):
            register = g.register(1, g.slice(enables, bit, 1), g.slice(data, bit, 1))
            g.instance_paths[register] = (f"g_register[{bit}]",)
            registers.append(register)
            g.cc_output(register, 1, f"q{bit}")
        found = recognize(g)
        bank = next(s for s in found.structures if s.kind == "register_bank")
        self.assertEqual(bank.nodes, tuple(registers))
        packed = plan(g, found, LayoutConfig(), orientation="wide", compact=True)
        positions = [packed.slots[node] for node in registers]
        pitches = [(b[0]-a[0], b[1]-a[1]) for a, b in zip(positions, positions[1:])]
        self.assertEqual(len(set(pitches)), 1)

    def test_repeat_groups_single_component_sibling_instances(self):
        g = TCNetlist("single_component_instances")
        data = g.cc_input(1, "data")
        outputs = []
        for index in range(2):
            inverter = g.not1(data)
            g.instance_paths[inverter] = (f"lanes[{index}]",)
            outputs.append(inverter)
        g.cc_output(g.or1(*outputs), 1, "result")
        found = recognize(g)
        self.assertTrue(any(s.kind == "repeat" and s.nodes == tuple(outputs)
                            for s in found.structures))

    def test_auxiliary_constants_are_attached_to_their_consumers(self):
        g = TCNetlist("attach")
        data = g.cc_input(2, "data")
        constant = g.const(1, 2)
        result = g.andw(data, constant, 2)
        g.cc_output(result, 2, "result")
        found = recognize(g)
        attachment = next(s for s in found.structures
                          if s.kind == "attach" and s.nodes[0] == constant)
        floorplan = plan(g, found, LayoutConfig(), orientation="wide")
        anchor = attachment.hints["anchor"]
        distance = (abs(floorplan.slots[constant][0] - floorplan.slots[anchor][0])
                    + abs(floorplan.slots[constant][1] - floorplan.slots[anchor][1]))
        self.assertEqual(distance, 1)

    def test_tall_floorplan_packs_more_recorded_stages_per_column(self):
        g = TCNetlist("lanes")
        data = g.cc_input(24, "data")
        for index in range(24):
            bit = g.slice(data, index, 1)
            result = g.xor1(g.or1(g.and1(bit, g.not1(bit)), g.not1(bit)), bit)
            g.cc_output(result, 1, f"out{index}")
        found = recognize(g)
        wide = plan(g, found, LayoutConfig(), orientation="wide")
        tall = plan(g, found, LayoutConfig(), orientation="tall")
        wide_columns = len({x for x, _ in wide.slots.values()})
        tall_columns = len({x for x, _ in tall.slots.values()})
        wide_rows = len({y for _, y in wide.slots.values()})
        tall_rows = len({y for _, y in tall.slots.values()})
        self.assertLessEqual(tall_columns, wide_columns * 0.6)
        self.assertGreater(tall_rows, wide_rows)

    def test_wide_floorplan_remains_landscape_for_many_parallel_lanes(self):
        g = TCNetlist("many_lanes")
        data = g.cc_input(64, "data")
        for index in range(64):
            bit = g.slice(data, index, 1)
            result = g.xor1(g.or1(g.and1(bit, g.not1(bit)), g.not1(bit)), bit)
            g.cc_output(result, 1, f"out{index}")
        found = recognize(g)
        floorplan = plan(g, found, LayoutConfig(), orientation="wide")
        columns = len({x for x, _ in floorplan.slots.values()})
        rows = len({y for _, y in floorplan.slots.values()})
        self.assertGreater(columns, rows)
        self.assertGreater(len(floorplan.slots) / (columns * rows), 0.2)

    def test_geometry_legalization_packs_without_losing_semantic_nodes(self):
        g = TCNetlist("legalization")
        data = g.cc_input(64, "data")
        for index in range(64):
            bit = g.slice(data, index, 1)
            result = g.xor1(g.or1(g.and1(bit, g.not1(bit)), g.not1(bit)), bit)
            g.cc_output(result, 1, f"out{index}")
        found = recognize(g)
        original = plan(g, found, LayoutConfig(), orientation="wide")
        packed = plan(g, found, LayoutConfig(), orientation="wide", compact=True)
        columns = len({x for x, _ in packed.slots.values()})
        rows = len({y for _, y in packed.slots.values()})
        original_columns = len({x for x, _ in original.slots.values()})
        original_rows = len({y for _, y in original.slots.values()})
        self.assertCountEqual(packed.slots, range(len(g.nodes)))
        self.assertGreaterEqual(len(packed.slots) / (columns * rows),
                                len(original.slots) / (original_columns * original_rows))
        self.assertFalse([check for check in packed.invariants
                          if check.mandatory and not check.passed])
        self.assertTrue(any(guide["kind"] == "structure_preserving_compaction"
                            for guide in packed.guides))

    def test_compact_preserves_every_carry_slice_normalized_geometry(self):
        g = ripple(8)
        found = recognize(g)
        chain = next(s for s in found.structures if s.kind == "carry_chain")
        packed = plan(g, found, LayoutConfig(), orientation="wide", compact=True)
        shapes = []
        for shape in chain.hints["slices"]:
            base_x, base_y = packed.slots[shape[0]]
            shapes.append(tuple((packed.slots[node][0]-base_x, packed.slots[node][1]-base_y)
                                for node in shape))
        self.assertEqual(len(set(shapes)), 1)

    def test_semantic_debug_writes_architecture_and_legacy_previews(self):
        g = ripple(4)
        debug = {}
        route_and_emit(g, layout="semantic", verbose=False, debug=debug)
        with TemporaryDirectory() as scratch:
            directory = Path(scratch)
            write_debug(directory, debug, g, layout=True, routing=True, svg=True)
            expected = {
                "structure_graph.json",
                "structure_tree.json",
                "placement_constraints.json",
                "semantic_layout.svg",
                "stage_structure.svg",
                "stage_floorplan.svg",
                "stage_compact.svg",
                "stage_routed.svg",
                "layout_metrics.json",
                "area_report.json",
                "preview.svg",
            }
            self.assertTrue(expected <= {path.name for path in directory.iterdir()})

    def test_small_semantic_layout_tries_detailed_maze_after_structure(self):
        g = TCNetlist("small_semantic")
        data = g.cc_input(8, "data")
        enable = g.cc_input(1, "enable")
        for index in range(5):
            bit = g.slice(data, index, 1)
            value = g.register(1, enable, bit)
            value = g.xor1(value, bit)
            g.cc_output(value, 1, f"out{index}")
        debug = {}
        route_and_emit(g, layout="semantic", verbose=False, debug=debug)
        self.assertTrue(any("+maze" in candidate["name"] for candidate in debug["candidates"]))

    def test_large_compact_semantic_packs_its_regions_before_detailed_routing(self):
        g = TCNetlist("large_semantic_compaction")
        data = g.cc_input(24, "data")
        for index in range(24):
            bit = g.slice(data, index, 1)
            value = g.xor1(g.or1(g.and1(bit, g.not1(bit)), g.not1(bit)), bit)
            g.cc_output(value, 1, f"out{index}")
        self.assertGreater(len(g.nodes), 64)
        debug = {}
        route_and_emit(g, layout="semantic", verbose=False, debug=debug)
        maze = [
            candidate for candidate in debug["candidates"]
            if "+packed+maze" in candidate["name"]
        ]
        self.assertTrue(maze)
        packed_channel = [
            candidate for candidate in debug["candidates"]
            if "+packed" in candidate["name"] and "+maze" not in candidate["name"]
        ]
        self.assertTrue(packed_channel)
        best_maze = min(
            candidate["bounds"][0] * candidate["bounds"][1]
            for candidate in maze
        )
        best_channel = min(
            candidate["bounds"][0] * candidate["bounds"][1]
            for candidate in packed_channel
        )
        self.assertLess(best_maze, best_channel)
