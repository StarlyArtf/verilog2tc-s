import random
import unittest

from verilog2tc.field_decode import FieldPlanner
from verilog2tc.tech_map import map_yosys_to_tc


def literal(value, width):
    return [str((value >> bit) & 1) for bit in range(width)]


def comparison_cells(source, values, output_start):
    cells = {}
    for index, value in enumerate(values):
        output = output_start + index
        cells[str(output)] = {
            "type": "$eq",
            "connections": {
                "A": list(source),
                "B": literal(value, len(source)),
                "Y": [output],
            },
        }
    return cells


class FieldPlannerTests(unittest.TestCase):
    def test_repacks_a_fragmented_high_key_but_keeps_an_inner_selector(self):
        bits = list(range(32, 46))
        cells = {}
        selector = bits[4:7]
        high = bits[7:14]
        cells.update(comparison_cells(selector, range(8), 100))
        cells.update(comparison_cells(high, (3, 19, 23, 27, 35, 51, 55, 59, 99, 103, 111, 119), 120))
        planner = FieldPlanner(cells.values())

        # The low selector is one intact three-bit term. The useful high key is
        # split into 2 + 2 + 2 + 1 bits at the end of the comparison source.
        self.assertEqual(
            planner.plan_ranges(bits, (2, 2, 3, 2, 2, 2, 1)),
            ((3, 4),),
        )

    def test_combined_key_does_not_swallow_an_equivalent_selector(self):
        bits = list(range(10))
        # Eight full keys have the same estimated controls x cases value as
        # the complete three-bit selector they contain.
        values = tuple((selector << 4) | 0b0101 for selector in range(8))
        cells = comparison_cells(bits, values, 100)
        planner = FieldPlanner(cells.values())

        self.assertEqual(planner.plan_ranges(bits, (2, 2, 3, 3)), ())

    def test_fragmented_key_only_used_inside_wider_matches(self):
        bits = list(range(10))
        values = [op | (selector << 7)
                  for op in (3, 19, 51, 99) for selector in range(8)]
        cells = comparison_cells(bits, values, 100)
        planner = FieldPlanner(cells.values())
        self.assertEqual(planner.plan_ranges(bits[:7], (2, 2, 2, 1)), ((0, 4),))

    def test_repeated_projected_values_are_not_extra_controls(self):
        bits = list(range(10))
        values = [op | (selector << 7)
                  for op in (3, 19) for selector in range(8)]
        planner = FieldPlanner(comparison_cells(bits, values, 100).values())
        self.assertEqual(planner.plan_ranges(bits[:7], (2, 2, 2, 1)), ())

    def test_composed_key_is_reused_in_or_tree(self):
        word = list(range(2, 17))
        key = word[:7] + word[12:15]
        values = [op | (f << 7) for op in (3, 19, 51) for f in range(8)] + [99]
        cells = comparison_cells(key, values, 100)
        cells["any"] = {"type": "$reduce_or", "connections": {
            "A": list(range(100, 125)), "Y": [125]}}
        design = {"modules": {"top": {"cells": cells, "ports": {
            "word": {"direction": "input", "bits": word},
            "hits": {"direction": "output", "bits": list(range(100, 125))},
            "any_hit": {"direction": "output", "bits": [125]},
        }}}}
        graph, _ = map_yosys_to_tc(design, "top", field_decode=True)
        packed = [n for n in graph.nodes if n["kind"] == "equal" and n["bits"] == 10]
        self.assertEqual(len(packed), len(values))
        self.assertEqual(len({n["inputs"][0] for n in packed}), 1)
        self.assertFalse(any(n["kind"] == "equal" and n["bits"] == 7 for n in graph.nodes))
        for k in range(1024):
            raw = (k & 127) | ((k >> 7) << 12)
            hits = 1 << values.index(k) if k in values else 0
            self.assertEqual(graph.step_logical({"word": raw})[0],
                             {"hits": hits, "any_hit": int(bool(hits))})

    def test_composed_key_respects_clone_budget_and_qualifiers(self):
        key = list(range(10))
        extended = key + list(range(10, 17))
        direct = [op | (f << 7) for op in (3, 19, 51) for f in range(8)] + [99]
        cells = comparison_cells(key, direct, 100)
        cells.update(comparison_cells(extended, [(7 << 10) | k for k in range(25)], 200))
        # 25 + 25 - 2 overlapping low values = 48 clones, one over the
        # conservative limit for a 2048-instruction region.
        planner = FieldPlanner(cells.values())
        self.assertEqual(planner.plan_ranges(extended, (7, 3, 7)), ())
        del cells["224"]
        planner = FieldPlanner(cells.values())
        self.assertEqual(planner.plan_ranges(extended, (7, 3, 7)), ((0, 2),))

    def test_reuse_hits_without_constraining_short_matches(self):
        word = list(range(2, 24))
        key = word[:7] + word[9:12]
        short = [opcode | (f << 7) for opcode in (3, 19, 51) for f in range(8)]
        cells = comparison_cells(key, short, 100)
        # Qualifier bit 1 splits both keys and leaves bits on either side.
        long = [35 | (f << 7) | (q << 10) for f in (1, 2) for q in (1, 3)]
        cells.update(comparison_cells(key + word[14:17], long, 124))
        hits = list(range(100, 128))
        cells["any"] = {"type": "$reduce_or", "connections": {"A": hits, "Y": [128]}}
        design = {"modules": {"top": {"cells": cells, "ports": {
            "word": {"direction": "input", "bits": word},
            "hits": {"direction": "output", "bits": hits},
            "valid": {"direction": "output", "bits": [128]},
        }}}}
        graph, _ = map_yosys_to_tc(design, "top", field_decode=True)
        widths = [n["bits"] for n in graph.nodes if n["kind"] == "equal"]
        self.assertEqual(widths.count(10), 26)
        self.assertNotIn(7, widths)
        for q in range(8):
            for f in range(8):
                for op in (3, 19, 35, 51, 99):
                    raw = op | (f << 9) | (q << 14)
                    k = op | (f << 7)
                    full = k | (q << 10)
                    mask = sum(1 << i for i, v in enumerate(short) if v == k)
                    mask |= sum(1 << i for i, v in enumerate(long, len(short)) if v == full)
                    self.assertEqual(graph.step_logical({"word": raw})[0],
                                     {"hits": mask, "valid": int(bool(mask))})
    def test_uses_only_proven_control_enables(self):
        word = list(range(2, 6))
        for inverted in (False, True):
            cells = comparison_cells(word, range(9), 20)
            cells["valid"] = {"type": "$reduce_or", "connections": {
                "A": list(range(20, 28)), "Y": [30]}}
            if inverted:
                cells["invalid"] = {"type": "$not", "connections": {"A": [30], "Y": [31]}}
            cells["code"] = {"type": "$mux", "connections": {
                "A": ["0", "0"], "B": ["1", "1"], "S": [20], "Y": [32, 33]}}
            cells["merge"] = {"type": "$or", "connections": {
                "A": [32, 33], "B": [21, "0"], "Y": [34, 35]}}
            design = {"modules": {"top": {"cells": cells, "ports": {
                "word": {"direction": "input", "bits": word},
                "code": {"direction": "output", "bits": [34, 35]},
                "uncovered": {"direction": "output", "bits": [21, 28]},
                "always": {"direction": "output", "bits": [21, "1"]},
                "flag": {"direction": "output", "bits": [31 if inverted else 30]},
            }}}}
            graph, _ = map_yosys_to_tc(design, "top", field_decode=True)
            baseline, _ = map_yosys_to_tc(design, "top", field_decode=False)
            outputs = {n["label"]: n["inputs"][0] for n in graph.nodes if n["kind"] == "cc_output"}
            mux = graph.nodes[outputs["code"]]
            self.assertEqual(mux["kind"], "mux_word")
            self.assertEqual(mux["inputs"][0], outputs["flag"])
            for raw in range(16):
                self.assertEqual(graph.step_logical({"word": raw})[0],
                                 baseline.step_logical({"word": raw})[0])

    def test_gates_only_covered_table_indices(self):
        word = list(range(2, 6))
        for uncovered in (False, True):
            cells = comparison_cells(word, range(9), 20)
            cells["valid"] = {"type": "$reduce_or", "connections": {
                "A": list(range(20, 28)), "Y": [30]}}
            cells["invalid"] = {"type": "$not", "connections": {"A": [30], "Y": [31]}}
            high = 28 if uncovered else 21
            cells["table"] = {"type": "$shiftx", "connections": {
                "A": literal(0x4321, 16), "B": ["0", "0", 20, high],
                "Y": [40, 41, 42, 43]}}
            design = {"modules": {"top": {"cells": cells, "ports": {
                "word": {"direction": "input", "bits": word},
                "result": {"direction": "output", "bits": [40, 41, 42, 43]},
                "invalid": {"direction": "output", "bits": [31]},
            }}}}
            for enabled in (False, True):
                g, _ = map_yosys_to_tc(design, "top", field_decode=enabled)
                out = next(n for n in g.nodes if n["label"] == "result")
                todo, seen = list(out["inputs"]), set()
                while todo:
                    idx = todo.pop()
                    if idx not in seen:
                        seen.add(idx)
                        todo.extend(g.nodes[idx]["inputs"])
                count = sum(g.nodes[idx]["kind"] == "equal" for idx in seen)
                self.assertEqual(count, 8 if enabled and not uncovered else 2)
                for raw in range(16):
                    index = int(raw == 0) + 2 * int(raw == high - 20)
                    self.assertEqual(g.step_logical({"word": raw})[0],
                                     {"result": index + 1, "invalid": int(raw >= 8)})

    def test_sparse_six_bit_field_is_not_inflated_to_a_full_switch(self):
        bits = list(range(6))
        cells = comparison_cells(bits, (1, 7, 42), 100)
        planner = FieldPlanner(cells.values())

        self.assertEqual(planner.plan_ranges(bits, (2, 2, 2)), ())

    def test_repacked_suffix_preserves_decoder_results(self):
        word = list(range(20, 43))
        source = (
            word[0:2] + word[4:6] + word[8:11]
            + word[12:14] + word[15:17] + word[18:20] + word[22:23]
        )
        selector = source[4:7]
        high = source[7:14]
        high_values = (3, 19, 23, 27, 35, 51, 55, 59, 99, 103, 111, 119)
        cells = comparison_cells(selector, range(8), 100)
        cells.update(comparison_cells(high, high_values, 110))
        design = {"modules": {"top": {
            "ports": {
                "word": {"direction": "input", "bits": word},
                "selector_hits": {"direction": "output", "bits": list(range(100, 108))},
                "high_hits": {"direction": "output", "bits": list(range(110, 122))},
            },
            "cells": cells,
        }}}

        graph, _ = map_yosys_to_tc(design, "top", field_decode=True)
        rng = random.Random(31)
        for value in [0, (1 << len(word)) - 1] + [rng.getrandbits(len(word)) for _ in range(100)]:
            selector_value = (value >> 8) & 7
            high_value = sum(
                ((value >> bit) & 1) << index
                for index, bit in enumerate((12, 13, 15, 16, 18, 19, 22))
            )
            expected_selector = sum(
                int(selector_value == constant) << index
                for index, constant in enumerate(range(8))
            )
            expected_high = sum(
                int(high_value == constant) << index
                for index, constant in enumerate(high_values)
            )
            self.assertEqual(
                graph.step_logical({"word": value})[0],
                {"selector_hits": expected_selector, "high_hits": expected_high},
            )


if __name__ == "__main__":
    unittest.main()
