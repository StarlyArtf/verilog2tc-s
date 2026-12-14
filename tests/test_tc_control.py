"""Exhaustive small circuits for O2 control and bit demand rewrites."""
from functools import reduce
import unittest

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_optimizer import TCOptimizer


class ControlTests(unittest.TestCase):
    def check_graph(self, graph, vectors):
        opt = TCOptimizer().run(graph)
        opt.validate_physical_widths()
        self.assertFalse({"rol", "ror"} & {n["kind"] for n in opt.nodes})
        state, new_state = {}, {}
        for vec in vectors:
            want, state, _ = graph.step(vec, state)
            got, new_state, _ = opt.step(vec, new_state)
            self.assertEqual(got, want, vec)
        return opt.optimizer_report["rewrites"]

    def test_mux_priority_repeated_keys_and_missing_codes(self):
        for codes in ((1, 3, 0, 1, 2), (3, 2, 0, 3)):
            g = TCNetlist(optimize=True)
            s = g.cc_input(2, "s")
            result = g.const(11, 4)
            for index, key in enumerate(codes):
                hit = g.eq(s, g.const(key, 2), 2)
                result = g.mux(hit, result, g.const(index, 4), 4)
            g.cc_output(result, 4, "y")
            rules = self.check_graph(g, [dict(s=i) for i in range(4)])
            self.assertEqual("mux_complete" in rules, len(set(codes)) == 4)

    def test_selector_reuse_and_inversion(self):
        g = TCNetlist(optimize=True)
        s = g.cc_input(2, "s")
        result = g.const(0, 5)
        for i in range(4):
            hit = g.eq(s, g.const(i, 2), 2)
            g.cc_output(hit, 1, f"hit{i}")
            result = g.mux(hit, result, g.const(i+1, 5), 5)
        g.cc_output(g.mux(g.not1(g.cc_input(1, "en")), result, g.const(31, 5), 5), 5, "y")
        rules = self.check_graph(g, [dict(s=i, en=j) for i in range(4) for j in range(2)])
        self.assertIn("mux_complete", rules)
        self.assertIn("mux_invert", rules)

    def test_demand_union_and_carry(self):
        g = TCNetlist(optimize=True)
        x = g.cc_input(8, "x")
        masked = g.xorw(x, g.const(240, 8), 8)
        g.cc_output(g.slice(masked, 0, 4), 4, "lo")
        q = g.register(8)
        g.wire_register(q, g.const(1, 1), masked)
        g.cc_output(g.slice(q, 4, 4), 4, "latched")
        g.cc_output(g.slice(g.add(x, g.const(1, 8), 8), 7, 1), 1, "carry")
        ignored = g.andw(x, g.const(63, 8), 8)
        g.cc_output(g.slice(g.lsr(ignored, g.const(2, 3), 8), 0, 4), 4, "middle")
        rules = self.check_graph(g, [dict(x=i) for i in range(256)])
        self.assertIn("demand_bits", rules)

    def test_narrow_low_and_ignore_mux_padding(self):
        g = TCNetlist(optimize=True)
        x, y = g.cc_input(4, "x"), g.cc_input(4, "y")
        s = g.cc_input(1, "s")
        a, b = g.concat2(x, y), g.concat2(y, x)
        for k, op in enumerate((g.add, g.mul, g.xorw)):
            g.cc_output(g.slice(op(a, b, 8), 0, 4), 4, f"r{k}")
        g.cc_output(g.slice(g.mux(s, a, g.concat2(x, x), 8), 0, 4), 4, "low")
        rules = self.check_graph(g, [dict(x=i, y=j, s=k)
                                     for i in range(16) for j in range(16) for k in range(2)])
        self.assertEqual(rules["narrow_low"], 3)
        self.assertIn("demand_bits", rules)

    def test_exact_comparison_sets_and_holes(self):
        for keys in ((2, 3), (1, 3, 9, 11), (1, 3, 9), tuple(range(16))):
            g = TCNetlist(optimize=True)
            x = g.cc_input(4, "x")
            hits = [g.eq(x, g.const(v, 4), 4) for v in keys]
            g.cc_output(reduce(g.or1, hits), 1, "y")
            rules = self.check_graph(g, [dict(x=i) for i in range(16)])
            self.assertEqual("compare_set" in rules, len(keys) != 3)

    def test_packed_flags_and_mutual_exclusion(self):
        g = TCNetlist(optimize=True)
        x = g.cc_input(3, "x")
        a, b, c = [g.eq(x, g.const(i, 3), 3) for i in range(3)]
        data = g.cc_input(1, "d")
        g.cc_output(g.and1(a, b), 1, "never")
        g.cc_output(g.and1(g.not1(a), g.or1(b, c)), 1, "guard")
        g.cc_output(g.and1(g.not1(a), g.or1(b, data)), 1, "needed")
        flags = g.concat2(g.concat2(a, b), data)
        for v in (0, 3, 7):
            g.cc_output(g.eq(flags, g.const(v, 3), 3), 1, f"v{v}")
        rules = self.check_graph(g, [dict(x=i, d=j) for i in range(8) for j in range(2)])
        self.assertEqual(rules["packed_test"], 2)
        self.assertEqual(rules["redundant_guard"], 1)
        self.assertIn("compare_conflict", rules)
