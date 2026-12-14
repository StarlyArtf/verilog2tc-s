"""Bounded TC equality search, global objectives and measured feedback."""
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest

from verilog2tc.cli import main
from verilog2tc.tc_cost import PROFILES, measure, score, select_layout
from verilog2tc.tc_egraph import EGraph
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_optimizer import TCOptimizer


class SearchTests(unittest.TestCase):
    def test_congruence_and_budget(self):
        eg = EGraph(8)
        a, b, c = (eg.add("leaf", i) for i in range(3))
        x, y = eg.add("or", a, c), eg.add("or", b, c)
        eg.union(a, b)
        eg.rebuild()
        self.assertEqual(eg.find(x), eg.find(y))
        root = eg.add("and", a, x)
        eg.saturate()
        self.assertEqual(eg.find(root), eg.find(a))
        self.assertLessEqual(len(eg.nodes), eg.LIMIT)
        self.assertIsInstance(eg.extract(root, "size")[1], int)

    def test_distributivity_and_cost(self):
        for outer, inner in (("and", "or"), ("or", "and"), ("mul", "add")):
            eg = EGraph(8)
            a, b, c = (eg.add("leaf", i) for i in range(3))
            old = eg.add(inner, eg.add(outer, a, b), eg.add(outer, a, c))
            new = eg.add(outer, a, eg.add(inner, b, c))
            eg.saturate()
            self.assertEqual(eg.find(old), eg.find(new))
            for profile in PROFILES.values():
                self.assertEqual(len(eg.extract(old, profile)[2]), 2)

    @staticmethod
    def example():
        g = TCNetlist(optimize=True)
        a, b, c, d = [g.cc_input(8, x) for x in "abcd"]
        s = g.cc_input(1, "s")
        g.cc_output(g.add(g.mux(s, a, b, 8), g.mux(s, c, d, 8), 8), 8, "sum")
        g.cc_output(g.andw(g.notw(a, 8), g.notw(b, 8), 8), 8, "mask")
        return g

    def test_profiles_keep_boundaries_and_semantics(self):
        g = self.example()
        q = g.register(8)
        inputs = {n["label"]: n["id"] for n in g.nodes if n["kind"] == "cc_input"}
        g.wire_register(q, inputs["s"], g.add(q, inputs["a"], 8))
        g.cc_output(q, 8, "q")
        parent = TCOptimizer().run(g)
        for level, profile in PROFILES.items():
            candidate = TCOptimizer(level).run(g)
            candidate.validate_physical_widths()
            self.assertLessEqual(score(measure(candidate), profile), score(measure(parent), profile))
            self.assertLess(len(candidate.nodes), len(parent.nodes))
            self.assertNotIn("rol", {n["kind"] for n in candidate.nodes})
            self.assertNotIn("ror", {n["kind"] for n in candidate.nodes})
            before, after = {}, {}
            rng = random.Random(285)
            for t in range(128):
                inputs = dict(s=t%2, **{k:rng.getrandbits(8) for k in "abcd"})
                expected, before, _ = g.step(inputs, before)
                got, after, _ = candidate.step(inputs, after)
                self.assertEqual(got, expected)

    def test_layout_feedback_and_failure_recovery(self):
        for failure in (True, False):
            g = TCOptimizer(3).run(self.example())
            def route(graph):
                if failure and graph is g:
                    raise RuntimeError("blocked")
                area = 1000000 if graph is g else 100
                return b"ok", dict(area=area, layout_metrics=dict(wire_length=80, wire_crossings=5)), {}
            chosen, _, _, _ = select_layout(g, route)
            self.assertIs(chosen, g.layout_baseline)
            self.assertEqual(chosen.optimizer_report["selected"], "O2")
            self.assertEqual(len(chosen.optimizer_report["layouts"]), 2)

    def test_cli_levels(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp)/"tiny.v"
            p.write_text("module tiny(input [7:0] x, y, output [7:0] z); assign z = (~x) & (~y); endmodule")
            for level in PROFILES:
                folder = Path(tmp)/str(level)
                self.assertEqual(main([str(p), "-t", "tiny", f"-O{level}", "--quiet", "--debug",
                                       "-l", "pcl", "--effort", "fast", "-o", str(folder)]), 0)
                report = json.loads((folder/"layout_debug"/"optimizer.json").read_text())
                self.assertEqual(report["level"], level)
                self.assertEqual(report["search"]["profile"], PROFILES[level])
                self.assertEqual(report["cost"]["parts"], report["final"])
