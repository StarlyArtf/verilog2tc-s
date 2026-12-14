import random
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from verilog2tc.cli import main
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_optimizer import TCOptimizer
from verilog2tc.tc_provenance import validate_provenance
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


def window_design(size, width, sw):
    data = list(range(2, 2+size))
    index = list(range(2+size, 2+size+sw))
    result = list(range(2+size+sw, 2+size+sw+width))
    return {"modules": {"top": {
        "ports": {"data": {"direction": "input", "bits": data},
                  "idx": {"direction": "input", "bits": index},
                  "y": {"direction": "output", "bits": result}},
        "cells": {"slice": {"type": "$shiftx", "connections": {
            "A": data, "B": index, "Y": result}}},
    }}}


class TCOptimizerTests(unittest.TestCase):
    def test_windows_across_words_and_outside(self):
        rng = random.Random(735)
        for size, width, sw in ((8, 1, 3), (32, 1, 3), (17, 5, 6), (32, 8, 5),
                                (64, 1, 7), (65, 1, 7), (97, 32, 8), (128, 64, 8),
                                (129, 4, 9), (256, 17, 8), (512, 1, 9)):
            with self.subTest(size=size, width=width):
                g, _ = map_yosys_to_tc(window_design(size, width, sw), "top")
                self.assertFalse(validate_provenance(g))
                self.assertTrue(any(n["kind"] == "lsr" for n in g.nodes))
                self.assertFalse(any(n["kind"] in ("rol", "ror") for n in g.nodes))
                for offset in range(1 << sw):
                    data = rng.getrandbits(size)
                    actual = g.step_logical({"data": data, "idx": offset})[0]["y"]
                    self.assertEqual(actual, (data >> offset) & ((1 << width)-1), offset)

    def test_real_rtl_index_and_slice(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "select.v"
            p.write_text("""module top(input [31:0] a, input [2:0] i,
                           output y, output [7:0] z);
                           assign y=a[i]; assign z=a[i +: 8]; endmodule""")
            design = run_yosys_to_json([str(p)], "top", verbose=False)
            base, _ = map_yosys_to_tc(*design, opt_level=0)
            g, _ = map_yosys_to_tc(*design)
            self.assertLess(len(g.nodes), len(base.nodes))
            self.assertEqual(sum(n["kind"] == "lsr" for n in g.nodes), 1)
            for data in range(256):
                for i in range(8):
                    got = g.step_logical({"a": data, "i": i})[0]
                    self.assertEqual(got, {"y": (data >> i) & 1, "z": (data >> i) & 255})

    def test_optimized_dag_and_sequential_feedback(self):
        g = TCNetlist(optimize=True)
        a, b, c = [g.cc_input(8, n) for n in "abc"]
        s = g.cc_input(1, "s")
        q = g.register(8)
        g.wire_register(q, s, g.xorw(b, g.xorw(q, b, 8), 8))
        exprs = [g.orw(a, g.andw(a, b, 8), 8),
                 g.xorw(g.xorw(a, b, 8), b, 8),
                 g.add(g.add(a, g.const(3, 8), 8), g.const(5, 8), 8),
                 g.orw(g.andw(a, c, 8), g.andw(b, c, 8), 8),
                 g.mux(s, g.add(c, a, 8), g.add(c, b, 8), 8),
                 g.mux(s, g.mux(s, b, a, 8), c, 8), q]
        for i, expr in enumerate(exprs):
            g.cc_output(expr, 8, f"y{i}")
        optimized = TCOptimizer().run(g)
        self.assertLess(len(optimized.nodes), len(g.nodes))
        self.assertEqual(optimized.optimizer_report["rewrites"]["share_operator"], 2)
        optimized.validate_physical_widths()
        for value in range(256):
            inputs = dict(a=value, b=255-value, c=137, s=value % 2)
            self.assertEqual(g.step(inputs)[0], optimized.step(inputs)[0])

    def test_shared_arms_stay_shared(self):
        g = TCNetlist(optimize=True)
        a, b, c = [g.cc_input(8, n) for n in "abc"]
        s = g.cc_input(1, "s")
        u, v = g.add(a, b, 8), g.add(a, c, 8)
        g.cc_output(u, 8, "sum")
        g.cc_output(g.mux(s, u, v, 8), 8, "y")
        self.assertNotIn("share_operator", TCOptimizer().run(g).optimizer_report["rewrites"])

    def test_rotate_helpers_wrap_all_amounts(self):
        for width in (1, 2, 5, 8, 13, 32, 64):
            g = TCNetlist(optimize=True)
            a, sh = g.cc_input(width, "a"), g.cc_input(8, "sh")
            g.cc_output(g.rol(a, sh, width), width, "l")
            g.cc_output(g.ror(a, sh, width), width, "r")
            mask = (1 << width) - 1
            x = 0xa17c50286b3842fd & mask
            for level in (0, 1, 2):
                graph = TCOptimizer(level).run(g)
                graph.validate_physical_widths()
                self.assertFalse({"rol", "ror"} & {n["kind"] for n in graph.nodes})
                for amount in range(256):
                    n = amount % width
                    actual = graph.step({"a": x, "sh": amount})[0]
                    self.assertEqual(actual, {"l": ((x << n) | (x >> (width-n))) & mask,
                                              "r": ((x >> n) | (x << (width-n))) & mask})

    def test_no_rotate_in_serialized_design(self):
        with TemporaryDirectory() as tmp:
            for level in (0, 2):
                path = Path(tmp) / f"level{level}"
                self.assertEqual(main(["tests/test_bitops.v", "-t", "bitops_unit", "-o", str(path),
                                       f"-O{level}", "--debug", "--verify", "--quiet"]), 0)
                board = parse_circuit_bytes((path/"circuit.data").read_bytes())
                self.assertFalse({"rol", "ror"} & {c["kind"] for c in board["components"]})
                self.assertTrue((path/"layout_debug"/"optimizer.json").exists())

    def test_known_bits_across_mux_concat_shift_and_comparison(self):
        g = TCNetlist(optimize=True)
        x = g.cc_input(4, "x")
        s = g.cc_input(1, "s")
        a = g.concat2(x, g.const(0, 4))
        b = g.lsl(a, g.const(1, 3), 8)
        value = g.mux(s, a, b, 8)
        g.cc_output(g.andw(value, g.const(31, 8), 8), 8, "masked")
        g.cc_output(g.slice(value, 5, 3), 3, "zero")
        g.cc_output(g.eq(value, g.const(64, 8), 8), 1, "impossible")
        g.cc_output(g.orw(g.orw(value, g.const(128, 8), 8), g.const(128, 8), 8), 8, "set")
        opt = TCOptimizer().run(g)
        self.assertGreaterEqual(opt.optimizer_report["rewrites"]["known_bits"], 3)
        self.assertFalse({"and_word", "equal", "static_indexer"} & {n["kind"] for n in opt.nodes})
        for i in range(32):
            inp = dict(x=i >> 1, s=i & 1)
            self.assertEqual(g.step(inp)[0], opt.step(inp)[0])

    def test_balance_share_and_fuse(self):
        from functools import reduce
        g = TCNetlist(optimize=True)
        a = [g.cc_input(1, f"x{i}") for i in range(10)]
        g.cc_output(reduce(g.or1, a[2:7]), 1, "sub")
        g.cc_output(reduce(g.or1, a), 1, "all")
        g.cc_output(reduce(g.and1, a), 1, "and")
        g.cc_output(reduce(g.xor1, a + [a[3], a[5]]), 1, "parity")
        baseline = TCOptimizer(1).run(g)
        opt = TCOptimizer().run(g)
        report = opt.optimizer_report
        self.assertGreater(report["rewrites"]["reuse_group"], 0)
        self.assertLess(report["depth_final"], report["depth_before"])
        self.assertLess(len(opt.nodes), len(baseline.nodes))
        self.assertTrue({"or_3_bit", "and_3_bit"} <= {n["kind"] for n in opt.nodes})
        for i in range(1024):
            inp = {f"x{j}": (i >> j) & 1 for j in range(10)}
            self.assertEqual(g.step(inp)[0], opt.step(inp)[0])

    def test_merge_masks_preserves_overlapping_conditions_and_shared_mux(self):
        from functools import reduce
        g = TCNetlist(optimize=True)
        inputs = [g.cc_input(1, f"x{i}") for i in range(7)]
        masks = [g.mux(x, g.const(0, 5), g.const(c, 5), 5)
                 for x, c in zip(inputs, [3, 5, 3, 5, 3, 3, 5])]
        g.cc_output(masks[0], 5, "keep")
        g.cc_output(reduce(lambda a, b: g.orw(a, b, 5), masks), 5, "y")
        opt = TCOptimizer().run(g)
        self.assertEqual(opt.optimizer_report["rewrites"]["merge_masks"], 4)
        self.assertEqual(sum(n["kind"] == "mux_word" for n in opt.nodes), 3)
        for i in range(128):
            inp = {f"x{j}": (i >> j) & 1 for j in range(7)}
            self.assertEqual(g.step(inp)[0], opt.step(inp)[0])
