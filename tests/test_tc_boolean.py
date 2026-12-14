"""Exhaustive checks of small control cones and their sharing boundaries."""
from functools import reduce
import unittest

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_optimizer import TCOptimizer


class BooleanTests(unittest.TestCase):
    def check(self, g, vectors):
        result = TCOptimizer().run(g)
        result.validate_physical_widths()
        for vec in vectors:
            self.assertEqual(result.step(vec)[0], g.step(vec)[0], vec)
        self.assertLess(len(result.nodes), len(g.nodes))
        return result.optimizer_report["rewrites"]

    def test_six_inputs_and_repeated_literals(self):
        g = TCNetlist(optimize=True)
        a, *others = [g.cc_input(1, str(i)) for i in range(6)]
        # The two disjoint cofactors cover the full domain.
        left = reduce(g.and1, others)
        right = reduce(g.or1, (g.not1(x) for x in others))
        g.cc_output(g.or1(g.and1(a, left), g.and1(a, right)), 1, "y")
        counts = self.check(g, [{str(j): (v >> j) & 1 for j in range(6)} for v in range(64)])
        self.assertIn("truth_table", counts)

    def test_compound_word_gates(self):
        g = TCNetlist(optimize=True)
        a, b = g.cc_input(4, "a"), g.cc_input(4, "b")
        for i, op in enumerate([g.andw, g.orw, g.xorw]):
            g.cc_output(g.notw(op(a, b, 4), 4), 4, str(i))
        counts = self.check(g, [dict(a=v&15, b=v>>4) for v in range(256)])
        self.assertEqual(counts["fuse_invert"], 3)

    def test_dense_comparison_complement(self):
        g = TCNetlist(optimize=True)
        a = g.cc_input(3, "a")
        hits = [g.eq(a, g.const(k, 3), 3) for k in range(8)]
        for k in (2, 3):
            g.cc_output(hits[k], 1, str(k))
        g.cc_output(reduce(g.or1, [hits[k] for k in (0, 1, 4, 5, 6, 7)]), 1, "valid")
        counts = self.check(g, [dict(a=i) for i in range(8)])
        self.assertIn("compare_complement", counts)

    def test_guarded_mux_keeps_shared_result(self):
        g = TCNetlist(optimize=True)
        a = g.cc_input(3, "a")
        x, y, z = [g.const(v, 4) for v in (1, 5, 8)]
        child = g.mux(g.eq(a, g.const(1, 3), 3), x, y, 4)
        root = g.mux(g.eq(a, g.const(2, 3), 3), z, child, 4)
        g.cc_output(child, 4, "child")
        g.cc_output(root, 4, "result")
        # A second private instance makes the impossible branch removable.
        extra = g.mux(g.eq(a, g.const(3, 3), 3), y, z, 4)
        g.cc_output(g.mux(g.eq(a, g.const(4, 3), 3), x, extra, 4), 4, "other")
        counts = self.check(g, [dict(a=i) for i in range(8)])
        self.assertIn("mux_path", counts)

    def test_partition_preserves_nonzero_default(self):
        g = TCNetlist(optimize=True)
        a = g.cc_input(3, "a")
        g.cc_output(g.slice(a, 2, 1), 1, "msb")
        y = g.const(15, 4)
        for k in (2, 6, 0, 1, 7, 4, 5):
            y = g.mux(g.eq(a, g.const(k, 3), 3), y, g.const(k+1, 4), 4)
        g.cc_output(y, 4, "y")
        counts = self.check(g, [dict(a=i) for i in range(8)])
        self.assertIn("mux_partition", counts)

    def test_overlapping_encoded_flags(self):
        g = TCNetlist(optimize=True)
        flags = [g.cc_input(1, str(i)) for i in range(6)]
        words = [g.mux(s, g.const(0, 3), g.const(v, 3), 3)
                 for s, v in zip(flags, (1, 2, 3, 4, 5, 6))]
        g.cc_output(reduce(lambda x, y: g.orw(x, y, 3), words), 3, "y")
        counts = self.check(g, [{str(j): (v >> j) & 1 for j in range(6)} for v in range(64)])
        self.assertIn("encode_flags", counts)
