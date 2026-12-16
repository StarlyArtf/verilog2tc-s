import itertools
import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_lcm import estimate_lcm
from verilog2tc.tc_optimizer import TCOptimizer
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


class LcmTests(unittest.TestCase):
    def test_threshold_and_external_use(self):
        g = TCNetlist(optimize=True)
        s = g.cc_input(1, "s")
        a, b, c, d = (g.cc_input(8, x) for x in "abcd")
        ab = g.mul(a, b, 8)
        value = g.add(ab, g.mul(c, d, 8), 8)
        g.cc_output(g.mux(s, a, value), 8, "out")
        self.assertEqual(estimate_lcm(g)["work"], 5)
        self.assertEqual(estimate_lcm(g, minimum=6)["below_threshold"], 3)
        g.cc_output(ab, 8, "shared")
        self.assertEqual(estimate_lcm(g)["work"], 0)
        self.assertEqual(estimate_lcm(g, minimum=3)["work"], 3)

    def test_div_rem_and_depth(self):
        g = TCNetlist(optimize=True)
        s = g.cc_input(1, "s")
        a, b = (g.cc_input(8, x) for x in "ab")
        g.cc_output(g.mux(s, g.div(a, b, 8), g.mod(a, b, 8)), 8, "out")
        self.assertEqual(estimate_lcm(g)["work"], 16)
        x = a
        for _ in range(11):
            x = g.inc(x, 8)
        g.cc_output(g.mux(s, b, x), 8, "deep")
        self.assertEqual(estimate_lcm(g)["work"], 25)
        self.assertEqual(estimate_lcm(g, max_depth=3)["work"], 16)

    def test_shared_inside_arm_counted_once(self):
        g = TCNetlist(optimize=True)
        s = g.cc_input(1, "s")
        a, b = (g.cc_input(8, x) for x in "ab")
        x = g.mul(a, b, 8)
        y = g.add(g.inc(x, 8), g.neg(x, 8), 8)
        g.cc_output(g.mux(s, a, y), 8, "out")
        self.assertEqual(estimate_lcm(g)["work"], 5)

    def test_electrical_switch_is_never_a_broadcast(self):
        for first in (True, False):
            g = TCNetlist(optimize=True)
            s, a = g.cc_input(1, "s"), g.cc_input(8, "a")
            mask = g.const(255, 8)
            x = g.switch(s, mask, repeated_bit=first)
            self.assertEqual(x, g.switch(s, mask, repeated_bit=not first))
            g.cc_output(g.andw(a, x, 8), 8, "y")
            result = TCOptimizer("fast").run(g)
            self.assertIn("switch_word", [n["kind"] for n in result.nodes])
            self.assertFalse(result.broadcast_masks)

    def test_masks_and_polarities(self):
        for form in ("concat", "mux", "partial", "unrelated"):
            g = TCNetlist(optimize=True)
            a, b = (g.cc_input(3, x) for x in "ab")
            s, t = (g.cc_input(1, x) for x in "st")
            m = g.concat_many([s]*3) if form == "concat" else g.mux(
                s, g.const(0, 3), g.const(5 if form == "partial" else 7, 3))
            other = g.notw(m, 3) if form != "unrelated" else g.concat_many([t]*3)
            g.cc_output(g.orw(g.andw(m, a, 3), g.andw(b, other, 3), 3), 3, "y")
            result = TCOptimizer("fast").run(g)
            if form in ("concat", "mux"):
                self.assertEqual([n["kind"] for n in result.nodes if not n["kind"].startswith("cc_")],
                                 ["mux_word"])
            for values in itertools.product(range(8), range(8), range(2), range(2)):
                inputs = dict(zip("abst", values))
                self.assertEqual(g.step(inputs)[0], result.step(inputs)[0])

    def test_rtl_broadcast(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mask.v"
            path.write_text("""module top(input [15:0] a,b,c,d,e,x, input en, output [15:0] y);
wire [15:0] t = a*b + c*d + e;
assign y = ({16{en}} & t) | ({16{~en}} & x);
endmodule""")
            design = run_yosys_to_json([str(path)], "top", verbose=False)
            baseline, _ = map_yosys_to_tc(*design, opt_level=2)
            result, _ = map_yosys_to_tc(*design, opt_level="fast")
            self.assertEqual(estimate_lcm(baseline)["work"], 0)
            self.assertEqual(estimate_lcm(result)["work"], 6)
            self.assertLess(len(result.nodes), len(baseline.nodes))
            for en in (0, 1):
                inputs = dict(a=65535, b=7, c=3, d=4, e=8, x=45, en=en)
                self.assertEqual(result.step(inputs)[0]["y"], 13 if en else 45)

    def test_private_paths_specialize_shared_selector(self):
        g = TCNetlist(optimize=True)
        a, b, c = [g.cc_input(4, name) for name in "abc"]
        s = g.cc_input(1, "s")
        shared = g.mux(s, c, g.div(a, b, 4))
        g.cc_output(g.mux(s, g.neg(shared, 4), g.inc(shared, 4)), 4, "y")
        result = TCOptimizer("fast").run(g)
        self.assertEqual(sum(n["kind"] == "mux_word" for n in result.nodes), 1)
        self.assertEqual(estimate_lcm(result)["work"], 9)
        for select, num, den in itertools.product(range(2), range(16), range(16)):
            data = dict(s=select, a=num, b=den, c=7)
            self.assertEqual(g.step(data)[0], result.step(data)[0])

    def test_branch_exhaustive_small_words(self):
        # Check even candidates that a particular LLVM version may discard.
        for op, side, constant in itertools.product(
                ("add", "mul", "div", "mod", "andw", "orw", "xorw", "lsl", "lsr", "asr"),
                (0, 1), (0, 1, 7)):
            g = TCNetlist(optimize=True)
            s = g.cc_input(1, "s")
            a, b = [g.cc_input(3, x) for x in "ab"]
            args = [a, b]
            args[side] = g.mux(s, g.const(constant, 3), args[side])
            g.cc_output(getattr(g, op)(*args, 3), 3, "y")
            result, changed = TCOptimizer("fast")._round(
                g.prune_unused(), search=Counter(), strategy="branch")
            if op in ("div", "mod") and side == 1 and constant in (0, 1):
                self.assertTrue(changed)
            for x, y, en in itertools.product(range(8), range(8), range(2)):
                data = dict(a=x, b=y, s=en)
                self.assertEqual(g.step(data)[0], result.step(data)[0], (op, side, constant, data))

    def test_branch_merge_polarities(self):
        for first, second, nested in itertools.product(range(2), repeat=3):
            g = TCNetlist(optimize=True)
            a, b = [g.cc_input(3, x) for x in "ab"]
            s, t = [g.cc_input(1, x) for x in "st"]
            z = g.const(0, 3)
            q = g.div(a, b, 3)
            inner = g.mux(t, z, q) if first else g.mux(t, q, z)
            if nested:
                out = g.mux(s, inner, q) if second else g.mux(s, q, inner)
            else:
                other = g.mux(s, z, q) if second else g.mux(s, q, z)
                out = g.orw(inner, other, 3)
            g.cc_output(out, 3, "y")
            result, changed = TCOptimizer("fast")._round(
                g.prune_unused(), search=Counter(), strategy="branch")
            self.assertTrue(changed)
            self.assertEqual(estimate_lcm(result)["work"], 8)
            for x, y, en, sel in itertools.product(range(8), range(8), range(2), range(2)):
                data = dict(a=x, b=y, s=en, t=sel)
                self.assertEqual(g.step(data)[0], result.step(data)[0])

    def test_external_divisor_use_stays_shared(self):
        g = TCNetlist(optimize=True)
        a, b = [g.cc_input(8, x) for x in "ab"]
        den = g.mux(g.cc_input(1, "s"), g.const(1, 8), b)
        g.cc_output(den, 8, "den")
        g.cc_output(g.div(a, den, 8), 8, "q")
        g.cc_output(g.mod(a, den, 8), 8, "r")
        _, changed = TCOptimizer("fast")._round(g, search=Counter(), strategy="branch")
        self.assertFalse(changed)

    def test_conditional_alu(self):
        path = Path(__file__).parent / "fixtures/lcm/ConditionalALU.v"
        design = run_yosys_to_json([str(path)], "ConditionalALU", verbose=False)
        base, _ = map_yosys_to_tc(*design, opt_level=2)
        result, _ = map_yosys_to_tc(*design, opt_level="fast")
        self.assertGreater(estimate_lcm(result)["work"], estimate_lcm(base)["work"])
        for op in ("mul", "div", "mod"):
            self.assertEqual(sum(n["kind"] == op for n in result.nodes),
                             sum(n["kind"] == op for n in base.nodes))
        for en, sel, b, y in itertools.product(range(2), range(2), (0, 1, 5), (0, 1, 65535)):
            data = dict(a=65535, b=b, c=18, d=34, x=77, y=y, enable=en, select=sel)
            self.assertEqual(result.step(data)[0], base.step(data)[0])
