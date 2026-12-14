import json
from pathlib import Path
import random
import tempfile
import unittest

from verilog2tc.cli import compile_verilog_to_tc
from verilog2tc.tc_binary import parse_circuit_v16
from verilog2tc.tc_hierarchical import export_auto_hierarchy, export_hierarchy
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_wide import SignalSegment, WideValue, materialize_range
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


def map_hdl(source):
    with tempfile.TemporaryDirectory() as directory:
        rtl = Path(directory) / "top.v"
        rtl.write_text(source, encoding="ascii")
        design, top = run_yosys_to_json([str(rtl)], "top")
    return map_yosys_to_tc(design, top)[0]


class WideLegalizationTests(unittest.TestCase):
    def test_field_decode_matches_disjoint_fields_and_signed_constants(self):
        bits = list(range(2, 10))
        fields = bits[:2] + bits[6:]
        design = {"modules": {"top": {
            "ports": {"a": {"direction": "input", "bits": bits},
                      "hit": {"direction": "output", "bits": [10]},
                      "miss": {"direction": "output", "bits": [11]}},
            "cells": {
                "hit": {"type": "$eq", "connections": {"A": fields, "B": list("1001"), "Y": [10]}},
                "miss": {"type": "$ne", "parameters": {"A_SIGNED": 1, "B_SIGNED": 1},
                         "connections": {"A": list("01"), "B": fields, "Y": [11]}},
            },
        }}}
        default, _ = map_yosys_to_tc(design, "top")
        self.assertTrue(any(n["kind"] == "equal" for n in default.nodes))
        graph, _ = map_yosys_to_tc(design, "top", field_decode=True)
        self.assertEqual({n["bits"] for n in graph.nodes if n["kind"] == "equal"}, {2})
        self.assertEqual({n["settings"][0] for n in graph.nodes if n["kind"] == "static_indexer"},
                         {0, 6})
        for a in range(256):
            field = (a & 3) | ((a >> 6) << 2)
            self.assertEqual(graph.step_logical({"a": a})[0],
                             {"hit": int(field == 9), "miss": int(field != 14)})

    def test_field_decode_shares_funct3_across_all_eight_matches(self):
        inst = list(range(2, 34))
        outputs = list(range(34, 42))
        key = inst[:7] + inst[12:15] + inst[25:]
        cells = {}
        for index, output in enumerate(outputs):
            constant = list(reversed(f"{(index << 7) | 0x33:017b}"))
            cells[str(index)] = {"type": "$eq", "connections": {
                "A": key, "B": constant, "Y": [output],
            }}
        design = {"modules": {"top": {"cells": cells, "ports": {
            "inst": {"direction": "input", "bits": inst},
            "hits": {"direction": "output", "bits": outputs},
        }}}}
        graph, _ = map_yosys_to_tc(design, "top", field_decode=True)
        field, = [n for n in graph.nodes if n["kind"] == "static_indexer"
                  and n["bits"] == 3 and n["settings"] == [12]]
        self.assertEqual(sum(n["kind"] == "equal" and field["id"] in n["inputs"]
                             for n in graph.nodes), 8)
        for index in range(8):
            inst_word = (index << 12) | 0x33
            for word, expected in ((inst_word, 1 << index), (inst_word ^ 1, 0),
                                   (inst_word | (1 << 25), 0)):
                self.assertEqual(graph.step_logical({"inst": word})[0]["hits"], expected)

    def test_field_decode_factors_complete_and_partial_selector_ranges(self):
        # A complete selector range collapses to its prefix. A dense partial
        # range keeps the missing value as an exclusion. Also use a hit alone.
        word = list(range(2, 10))
        key = word[:2] + word[3:6]
        cells = {}
        hits = []
        for prefix, count in ((1, 8), (2, 7)):
            for selector in range(count):
                result = 20 + len(hits)
                hits.append(result)
                constant = list(reversed(f"{selector:03b}{prefix:02b}"))
                cells[str(result)] = {"type": "$eq", "connections": {
                    "A": key, "B": constant, "Y": [result]}}
        acc = hits[0]
        for index, hit in enumerate(hits[1:]):
            cells[f"or{index}"] = {"type": "$or", "connections": {
                "A": [acc], "B": [hit], "Y": [40 + index]}}
            acc = 40 + index
        cells["miss"] = {"type": "$not", "connections": {"A": [acc], "Y": [60]}}
        cells["any"] = {"type": "$reduce_or", "connections": {"A": hits, "Y": [61]}}
        design = {"modules": {"top": {"cells": cells, "ports": {
            "word": {"direction": "input", "bits": word},
            "miss": {"direction": "output", "bits": [60]},
            "any_hit": {"direction": "output", "bits": [61]},
            "first": {"direction": "output", "bits": hits[:1]},
        }}}}
        default, _ = map_yosys_to_tc(design, "top")
        graph, _ = map_yosys_to_tc(design, "top", field_decode=True)
        self.assertLess(len(graph.nodes), len(default.nodes))
        self.assertEqual(sum(n["kind"] == "equal" and n["bits"] == 3
                             for n in graph.nodes), 2)
        for word in range(256):
            prefix, selector = word & 3, (word >> 3) & 7
            match = prefix == 1 or (prefix == 2 and selector != 7)
            expected = {"any_hit": int(match), "miss": int(not match),
                        "first": int(prefix == 1 and selector == 0)}
            for netlist in (default, graph):
                self.assertEqual(netlist.step_logical({"word": word})[0], expected)

    def test_carries_and_borrows_cross_every_physical_boundary(self):
        rng = random.Random(17)
        for width in (65, 96, 127, 128, 129, 256, 512):
            with self.subTest(width=width):
                graph = map_hdl(f"""
                    module top(input [{width-1}:0] a, b,
                               output [{width-1}:0] sum, diff);
                       assign sum = a + b;
                       assign diff = a - b;
                    endmodule
                """)
                mask = (1 << width) - 1
                pairs = [(0, 0), (mask, mask), (mask, 1), (0, 1), (1 << 64, 1)]
                pairs += [(rng.getrandbits(width), rng.getrandbits(width)) for _ in range(20)]
                for a, b in pairs:
                    self.assertEqual(graph.step_logical({"a": a, "b": b})[0],
                                     {"sum": (a + b) & mask, "diff": (a - b) & mask})
                self.assertEqual(graph.validate_physical_widths()["maximum_physical_width"], 64)

    def test_mixed_signed_widths_and_extended_result_round_trip(self):
        rtl = """module top(input signed [64:0] a, input signed [7:0] b,
                            output signed [65:0] y);
                     assign y = a - b;
                 endmodule"""
        graph = map_hdl(rtl)
        self.assertEqual(graph.step_logical({"a": 1 << 64, "b": 127})[0]["y"],
                         (-(1 << 64) - 127) % (1 << 66))
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "top.v"
            source.write_text(rtl, encoding="ascii")
            stats = compile_verilog_to_tc([str(source)], str(Path(directory) / "output"),
                                         verify=True, cycles=24, verbose=False)
        self.assertEqual(stats["verification"]["cycles_verified"], 24)

    def test_wide_mul_div_mod_cross_limb_boundaries(self):
        for width in (65, 128, 129):
            with self.subTest(width=width):
                graph = map_hdl(f"""
                    module top(input [{width-1}:0] a, b,
                               output [{width-1}:0] p, q, r);
                        assign p = a * b;
                        assign q = a / b;
                        assign r = a % b;
                    endmodule
                """)
                mask = (1 << width) - 1
                vectors = [
                    (0, 1),
                    (1, 1),
                    ((1 << 64) | 3, (1 << 32) | 7),
                    (mask, 3),
                    (mask, 1 << 64),
                    (mask, 1 << (width - 1)),
                    (mask, 0),
                    (0x9E3779B97F4A7C15 << (width - 64), 0x123456789ABCDEF),
                ]
                for a, b in vectors:
                    result, _, _ = graph.step_logical({"a": a, "b": b})
                    self.assertEqual(result, {
                        "p": (a * b) & mask,
                        "q": a // b if b else mask,
                        "r": a % b if b else a,
                    })
                self.assertEqual(
                    graph.validate_physical_widths()["maximum_physical_width"], 64,
                )

    def test_unsigned_power_of_two_divisor_uses_slices(self):
        # Keep the actual div/mod cells so this exercises the mapper even
        # when Yosys would lower the same Verilog to a shift before mapping.
        a = list(range(2, 131))
        for shift, width in ((0, 129), (63, 64), (64, 129), (65, 65), (128, 65), (130, 129)):
            with self.subTest(shift=shift, width=width):
                b = ["0"] * shift + ["1"]
                q = list(range(131, 131 + width))
                r = list(range(131 + width, 131 + 2 * width))
                design = {"modules": {"top": {
                    "ports": {"a": {"direction": "input", "bits": a},
                              "q": {"direction": "output", "bits": q},
                              "r": {"direction": "output", "bits": r}},
                    "cells": {"div": {"type": "$div", "connections": {"A": a, "B": b, "Y": q}},
                              "mod": {"type": "$mod", "connections": {"A": a, "B": b, "Y": r}}},
                }}}
                graph, _ = map_yosys_to_tc(design, "top")
                self.assertTrue({node["kind"] for node in graph.nodes} <= {
                    "cc_input", "cc_output", "concatenator_2", "constant", "off", "static_indexer",
                })
                mask = (1 << width) - 1
                for value in (0, (1 << 129) - 1, (1 << 128) | (1 << 64) | 5):
                    self.assertEqual(graph.step_logical({"a": value})[0], {
                        "q": (value >> shift) & mask,
                        "r": (value % (1 << shift)) & mask,
                    })

    def test_word_borrow_reuse_reduces_128_bit_divider_size(self):
        graph = map_hdl("""
            module top(input [127:0] a, b, output [127:0] q);
                assign q = a / b;
            endmodule
        """)
        self.assertLess(len(graph.nodes), 1226)
        rng = random.Random(128)
        for index in range(1, 33):
            a = rng.getrandbits(128)
            b = rng.getrandbits(index * 4) or 1
            self.assertEqual(graph.step_logical({"a": a, "b": b})[0], {"q": a // b})

    def test_wide_signed_mul_div_mod(self):
        width = 65
        mask = (1 << width) - 1
        graph = map_hdl("""
            module top(input signed [64:0] a, b,
                       output signed [64:0] p, q, r);
                assign p = a * b;
                assign q = a / b;
                assign r = a % b;
            endmodule
        """)

        def signed(value):
            return value - (1 << width) if value & (1 << (width-1)) else value

        for raw_a, raw_b in (
            (7, 3), (mask, 2), (1 << 64, 3), (mask, mask),
            (1 << 64, mask), (0x7FFFFFFFFFFFFFFF, 0x1FFFFFFFFFFFFFFFF),
        ):
            a, b = signed(raw_a), signed(raw_b)
            quotient = abs(a) // abs(b)
            if (a < 0) != (b < 0):
                quotient = -quotient
            remainder = a - quotient * b
            result, _, _ = graph.step_logical({"a": raw_a, "b": raw_b})
            self.assertEqual(result, {
                "p": (a * b) & mask,
                "q": quotient & mask,
                "r": remainder & mask,
            })

    def test_widened_signed_64_bit_division_preserves_positive_overflow_bit(self):
        graph = map_hdl("""
            module top(input signed [63:0] a, b, output signed [128:0] p, q, r);
                wire signed [64:0] a_ext = {a[63], a};
                wire signed [64:0] b_ext = {b[63], b};
                assign p = a * b;
                assign q = a_ext / b_ext;
                assign r = a_ext % b_ext;
            endmodule
        """)
        mask = (1 << 129) - 1
        for a, b in ((-(1 << 63), -1), (-(1 << 63), 1), (-7, 3), (7, -3), (7, 0), (-7, 0)):
            if b:
                q = abs(a) // abs(b)
                if (a < 0) != (b < 0):
                    q = -q
            else:
                q = 1 if a < 0 else -1
            self.assertEqual(graph.step_logical({"a": a & ((1 << 64) - 1),
                                                 "b": b & ((1 << 64) - 1)})[0], {
                "p": (a * b) & mask, "q": q & mask, "r": (a - q * b) & mask,
            })
        self.assertEqual(sum(node["kind"] == "div" for node in graph.nodes), 1)
        self.assertEqual(sum(node["kind"] == "mod" for node in graph.nodes), 1)

    def test_auto_hierarchy_extracts_logic_from_a_single_module(self):
        graph = map_hdl("""
            module top(input clk, input [64:0] a, b, output reg [64:0] q);
                always @(posedge clk) q <= a / b;
            endmodule
        """)
        for layout in ("channels", "pcl", "pcl-ex"):
            with self.subTest(layout=layout):
                with tempfile.TemporaryDirectory() as directory:
                    package = Path(directory)
                    export = export_auto_hierarchy(
                        graph, {"clk"}, package, "top", LayoutConfig(effort="fast"),
                        top_kind="foundry", layout_mode=layout,
                    )
                    manifest = json.loads((package / "hierarchy.json").read_text(encoding="utf-8"))
                    self.assertEqual(manifest["hierarchy"], "auto")
                    self.assertTrue(export.definitions)
                    board = parse_circuit_v16(str(export.top_path))
                    self.assertEqual(sum(c["kind"] == "custom" for c in board["components"]),
                                     len(manifest["instances"]["top"]))
                    for path in export.definitions.values():
                        child = parse_circuit_v16(str(path))
                        self.assertFalse(any(c["kind"].startswith("register") for c in child["components"]))
                    inputs = {"a": (1 << 65) - 1, "b": 3}
                    state = export.graph.step_logical(inputs)[1]
                    self.assertEqual(export.graph.step_logical(inputs, state)[0],
                                     {"q": ((1 << 65) - 1) // 3})

    def test_register_chunks_share_reset_enable_and_clock(self):
        graph = map_hdl("""
            module top(input clk, rst, en, input [128:0] d, output reg [128:0] q);
                always @(posedge clk) if (rst) q <= 129'h100000000000000000000000000000001;
                else if (en) q <= d;
            endmodule
        """)
        state = {}
        reset = (1 << 128) | 1
        payload = (1 << 120) | 0x1212
        for rst, en, d, expected in [(1, 0, 5, 0), (0, 0, 9, reset),
                                      (0, 1, payload, reset), (0, 0, 9, payload)]:
            output, state, _ = graph.step_logical({"rst": rst, "en": en, "d": d}, state)
            self.assertEqual(output["q"], expected)
        bank, = graph.chunk_lowerings.values()
        self.assertEqual([piece.offset for piece in bank.chunks], [0, 64, 128])
        self.assertEqual(len({piece.control_in for piece in bank.chunks}), 1)

    def test_wide_barrel_shifts_across_word_boundaries_and_saturate(self):
        width = 128
        graph = map_hdl("""
            module top(input signed [127:0] a, input [69:0] s,
                       output [127:0] l, r, ar);
                assign l = a << s;
                assign r = a >> s;
                assign ar = a >>> s;
            endmodule
        """)
        value = (1 << 127) | (1 << 64) | 3
        mask = (1 << width) - 1
        for s in (0, 1, 63, 64, 65, 127, 128, 129, 1 << 68):
            result, _, _ = graph.step_logical({"a": value, "s": s})
            self.assertEqual(result, {
                "l": (value << s) & mask if s < width else 0,
                "r": value >> s if s < width else 0,
                "ar": ((value - (1 << width)) >> min(s, width)) & mask,
            })

    def test_foundry_parent_connects_chunks_to_real_child_pin_offsets(self):
        rtl = """
            module child(input [128:0] a, output [128:0] y);
                assign y = {a[127:0], a[128]};
            endmodule
            module top(input [128:0] a, output [128:0] y);
                child inst(a, y);
            endmodule
        """
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "top.v"
            source.write_text(rtl, encoding="ascii")
            design, top = run_yosys_to_json([str(source)], "top", flatten=False)
            output = Path(directory) / "result"
            result = export_hierarchy(design, top, output, "wide")
            manifest = json.loads((output / "hierarchy.json").read_text())
            child = manifest["definitions"]["child"]
            self.assertEqual([(p[1], p[2]) for p in child["port_bundles"]["a"]["chunks"]],
                             [(0, 64), (64, 64), (128, 1)])
            public = child["ports"]
            self.assertEqual(len({tuple(p["offset"]) for p in public}), 6)
            board = parse_circuit_v16(str(result.top_path))
            self.assertEqual(sum(c["kind"] == "custom" for c in board["components"]), 1)
            a = (1 << 128) | (1 << 67) | 6
            self.assertEqual(result.graph.step_logical({"a": a})[0], {"y": (1 << 68) | 13})

    def test_sign_fill_stays_virtual_and_materializes_once_per_slice(self):
        graph = TCNetlist(optimize=True)
        signal = graph.cc_input(1, "sign")
        value = WideValue(1, (SignalSegment(signal, 0, 1),)).sign_extend(256)
        self.assertEqual(len(value.segments), 1)
        self.assertEqual(len(graph.nodes), 1)
        cache = {}
        part = materialize_range(graph, value, 41, 64, cache=cache)
        self.assertEqual(materialize_range(graph, value, 128, 64, cache=cache), part)
        graph.cc_output(part, 64, "out")
        self.assertEqual(graph.step({"sign": 1})[0]["out"], (1 << 64) - 1)
        self.assertEqual(graph.step({"sign": 0})[0]["out"], 0)

    def test_signed_dynamic_shiftx_preserves_defined_bits_on_both_edges(self):
        a = list(range(2, 132))
        amount = list(range(132, 142))
        output = list(range(142, 222))
        design = {"modules": {"top": {
            "ports": {"a": {"direction": "input", "bits": a},
                      "amount": {"direction": "input", "bits": amount},
                      "y": {"direction": "output", "bits": output}},
            "cells": {"window": {"type": "$shiftx", "parameters": {"B_SIGNED": 1},
                                  "connections": {"A": a, "B": amount, "Y": output}}},
        }}}
        graph, _ = map_yosys_to_tc(design, "top")
        value = (1 << 129) | (1 << 64) | 5
        for offset in (-512, -81, -79, -64, -1, 0, 63, 64, 127, 129, 130, 511):
            expected = ((value << -offset) if offset < 0 else (value >> offset)) & ((1 << 80) - 1)
            self.assertEqual(graph.step_logical({"a": value, "amount": offset % 1024})[0]["y"], expected)

    def test_wide_comparison_uses_low_words_only_when_higher_words_match(self):
        graph = map_hdl("""
            module top(input signed [255:0] a, b, output lt, signed_lt);
                assign lt = $unsigned(a) < $unsigned(b);
                assign signed_lt = a < b;
            endmodule
        """)
        mask = (1 << 256) - 1
        for a, b in ((0, 1), (1, 0), (7, 7), (1 << 64, 1), (1, 1 << 64),
                     (1 << 255, 0), ((1 << 255) | 5, (1 << 255) | 7), (mask, 0)):
            want_signed = (a ^ (1 << 255)) < (b ^ (1 << 255))
            self.assertEqual(graph.step_logical({"a": a, "b": b})[0],
                             {"lt": int(a < b), "signed_lt": int(want_signed)})

    def test_signed_source_is_extended_before_a_wider_logical_right_shift(self):
        graph = map_hdl("""
            module top(input signed [64:0] a, input [7:0] s, output [127:0] y);
                assign y = a >> s;
            endmodule
        """)
        self.assertEqual(graph.step_logical({"a": (1 << 65) - 1, "s": 1})[0],
                         {"y": (1 << 127) - 1})

    def test_binary_mux_with_wide_arms_and_a_fixed_selector_bit(self):
        ports = {name: {"direction": "input", "bits": list(range(2 + 129*i, 2 + 129*(i+1)))}
                 for i, name in enumerate(("a", "b", "c", "d"))}
        ports["s"] = {"direction": "input", "bits": [518]}
        ports["y"] = {"direction": "output", "bits": list(range(519, 648))}
        cell = {
            "type": "$bmux", "parameters": {"WIDTH": 129, "S_WIDTH": 2},
            "connections": {"A": sum((ports[name]["bits"] for name in "abcd"), []),
                            "S": ["1", 518], "Y": ports["y"]["bits"]},
        }
        graph, _ = map_yosys_to_tc({"modules": {"top": {"ports": ports, "cells": {"s": cell}}}}, "top")
        inputs = {"a": 0, "b": (1 << 128) | 3, "c": 7, "d": (1 << 71) | 9}
        self.assertEqual(graph.step_logical({**inputs, "s": 0})[0]["y"], inputs["b"])
        self.assertEqual(graph.step_logical({**inputs, "s": 1})[0]["y"], inputs["d"])

    def test_hidden_nonzero_initial_state_reports_unsupported_semantics(self):
        q = list(range(3, 132))
        design = {"modules": {"top": {
            "ports": {"clk": {"direction": "input", "bits": [2]},
                      "q": {"direction": "output", "bits": q}},
            "netnames": {"$hidden": {"bits": q, "hide_name": 1,
                                     "attributes": {"init": "1" + "0"*128}}},
            "cells": {"state": {"type": "$dff", "connections": {
                "CLK": [2], "D": ["0"]*129, "Q": q}}},
        }}}
        with self.assertRaisesRegex(ValueError, "nonzero register initialization"):
            map_yosys_to_tc(design, "top")
