"""Regression checks for the optional tc-toolkit scoring backend."""
import sys
import unittest
from unittest.mock import patch

from verilog2tc.tc_cost import measure, score
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_optimizer import TCOptimizer
from verilog2tc.tc_player_cost import estimate, _sinkable

try:
    from llvmlite import binding as llvm
except (ImportError, OSError):
    llvm = None


class PlayerCostTests(unittest.TestCase):
    def test_fallback_without_llvm(self):
        g = TCNetlist()
        x = g.cc_input(8, "x")
        g.cc_output(g.inc(x, 8), 8, "y")
        with patch.dict(sys.modules, {"llvmlite": None}):
            cost = TCOptimizer("fast").run(g).optimizer_report["cost"]
            self.assertEqual(cost["player"]["backend"], "structural")
            self.assertEqual(score(cost, "simulation")[0], cost["work"])

    def test_player_work_has_priority_over_structure(self):
        cost = dict(parts=10, cells=8, work=20, depth=3, pins=12, excess_loads=0,
                    player=dict(work=9, sinkable=0))
        other = dict(cost, parts=9, work=12, player=dict(work=10, sinkable=8))
        self.assertLess(score(cost, "simulation"), score(other, "simulation"))
        self.assertGreater(score(cost, "size"), score(other, "size"))

    @unittest.skipUnless(llvm, "optional player backend")
    def test_dead_work_and_identical_expressions(self):
        g = TCNetlist(optimize=False)
        a, b = [g.cc_input(32, x) for x in "ab"]
        g.cc_output(g.add(a, b, 32), 32, "x")
        g.cc_output(g.add(b, a, 32), 32, "y")
        g.mul(a, b, 32)
        m = estimate(g)
        self.assertLess(m["after"], m["before"])
        self.assertEqual(m["opcodes"]["add"], 1)
        self.assertNotIn("mul", m["opcodes"])
        self.assertEqual(m["opcodes"]["store"], 2)

    @unittest.skipUnless(llvm, "optional player backend")
    def test_private_arm_thresholds_and_sharing(self):
        code = """define i32 @f(i32 %x, i1 %c) {
          %a = add i32 %x, 3
          %b = xor i32 %a, 2
          %d = sub i32 %b, 1
          %e = shl i32 %d, 3
          %f = or i32 %e, 5
          %g = select i1 %c, i32 %f, i32 %x
          ret i32 %g
        }"""
        for shared in (False, True):
            with llvm.parse_assembly(code.replace("i32 %f, i32 %x", "i32 %f, i32 %a") if shared else code) as m:
                body = list(next(m.get_function("f").blocks).instructions)
                self.assertEqual(_sinkable(body), 0 if shared else 5)
                self.assertEqual(_sinkable(body, rounds=4), 0)

    @unittest.skipUnless(llvm, "optional player backend")
    def test_word_operations_decoder_and_feedback(self):
        g = TCNetlist()
        a, b = [g.cc_input(8, x) for x in "ab"]
        enable = g.cc_input(1, "en")
        q = g.register(8)
        g.wire_register(q, enable, g.add(a, q, 8))
        ops = [q, g.clz(a, 8), g.ctz(a, 8), g.div(a, b, 8), g.mod(a, b, 8),
               g.asr(a, b, 8), g.lsl(a, b, 8), g.lsr(a, b, 8),
               g.concat_many(g.decoder(g.slice(a, 0, 3), enable))]
        for i, v in enumerate(ops):
            g.cc_output(v, 8, f"o{i}")
        self.assertEqual(measure(g)["player"]["backend"], "llvm-o2")
