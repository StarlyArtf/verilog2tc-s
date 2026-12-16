import itertools
from collections import Counter
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from verilog2tc.tc_cost import score
from verilog2tc.tc_dispatch import estimate_fdp, field_candidates
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_optimizer import TCOptimizer
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


def decoder(width, values):
    g = TCNetlist(optimize=True)
    op = g.cc_input(width, "op")
    tests = [g.eq(op, g.const(v, width), width) for v in values]
    return g, tests


class DispatchTests(TestCase):
    def test_field_estimate_limits_and_duplicates(self):
        for width, values, expected in (
                (2, [0, 1, 1], 0), (2, [0, 1, 2], 16),
                (4, range(7), 0), (4, range(8), 144),
                (9, range(17), 306), (9, range(129), 0), (17, range(5), 0)):
            g, _ = decoder(width, values)
            self.assertEqual(estimate_fdp(g, {})["score"], expected)

    def test_only_link_to_the_winning_field(self):
        g, tests = decoder(2, range(4))
        other = g.cc_input(3, "other")
        hits = [g.eq(other, g.const(v, 3), 3) for v in range(5)]
        guard = g.or1(hits[1], hits[2])
        self.assertEqual(len(field_candidates(g)), 2)
        fdp = estimate_fdp(g, {tests[0]: 8, guard: 5})
        self.assertEqual((fdp["score"], fdp["linked_work"]), (48, 5))

    def test_gated_arms_require_disjoint_domains(self):
        for mode in ("exact", "subset", "overlap", "unrelated", "external"):
            g, hits = decoder(2, range(4))
            s = g.or1(hits[0], hits[1])
            other = g.cc_input(1, "other")
            t = {"exact": hits[2], "subset": g.and1(hits[3], other),
                 "overlap": g.or1(hits[1], hits[2]), "unrelated": other,
                 "external": hits[3]}[mode]
            a, b = [g.cc_input(4, k) for k in "ab"]
            zero = g.const(0, 4)
            left, right = g.mux(s, zero, a), g.mux(t, zero, b)
            g.cc_output(g.orw(left, right, 4), 4, "out")
            if mode == "external":
                g.cc_output(left, 4, "shared")
            for j, hit in enumerate(hits):
                g.cc_output(hit, 1, str(j))
            result, changed = TCOptimizer("fast", field_decode=True)._round(
                g.prune_unused(), search=Counter(), strategy="dispatch")
            self.assertEqual(changed, mode in ("exact", "subset"), mode)
            for op, extra in itertools.product(range(4), range(2)):
                inputs = dict(op=op, other=extra, a=3, b=12)
                self.assertEqual(g.step(inputs)[0], result.step(inputs)[0])

    def test_guard_against_losing_a_field(self):
        g, hits = decoder(2, range(4))
        for j, hit in enumerate(hits):
            g.cc_output(hit, 1, str(j))
        optimizer = TCOptimizer("fast", field_decode=True)
        base = g.prune_unused()
        base.optimizer_report = dict(cost=optimizer._measure(base))
        cheaper = optimizer._measure(base)
        cheaper["player"]["fdp"]["score"] = 0
        cheaper["player"]["work"] = 0
        self.assertLess(score(cheaper, "simulation"), score(base.optimizer_report["cost"], "simulation"))
        with patch.object(optimizer, "_round", return_value=(base.prune_unused(), True)), \
                patch.object(optimizer, "_measure", return_value=cheaper):
            result = optimizer._search(base)
        self.assertIs(result, base)
        self.assertTrue(all(t["rejected"] == "field_regression"
                            for t in result.optimizer_report["search"]["trials"]))

    def test_alu_joint_search(self):
        path = Path(__file__).parent / "fixtures/lcm/DispatchALU.v"
        design = run_yosys_to_json([str(path)], "DispatchALU", verbose=False)
        plain, _ = map_yosys_to_tc(*design, opt_level="fast")
        joint, _ = map_yosys_to_tc(*design, opt_level="fast", field_decode=True)
        self.assertNotIn("dispatch_merge", plain.optimizer_report["search"])
        report = joint.optimizer_report
        self.assertGreater(report["search"]["dispatch_merge"], 0)
        self.assertEqual(report["cost"]["player"]["fdp"]["score"], 40)
        self.assertGreaterEqual(report["cost"]["player"]["fdp"]["linked_work"], 21)
        for op, b in itertools.product(range(8), (0, 1, 7, 65535)):
            data = dict(op=op, a=65535, b=b, c=23, d=64)
            self.assertEqual(joint.step(data)[0], plain.step(data)[0])
