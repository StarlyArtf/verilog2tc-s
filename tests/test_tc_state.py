from collections import Counter
from copy import deepcopy
import random
import unittest

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_optimizer import TCOptimizer
from verilog2tc.tc_state import rewrite_state


def assert_cycles_equal(test, original, optimized, cycles):
    old_state = {}
    new_state = {}
    for values in cycles:
        expected, old_state, _ = original.step(values, old_state)
        actual, new_state, _ = optimized.step(values, new_state)
        test.assertEqual(actual, expected, values)


class StateRewriteTests(unittest.TestCase):
    def test_pack_independent_registers_with_the_same_enable(self):
        g = TCNetlist(optimize=True)
        enable = g.cc_input(1, "en")
        a = g.cc_input(8, "a")
        b = g.cc_input(8, "b")
        low = g.register(8)
        high = g.register(8)
        g.wire_register(low, enable, a)
        g.wire_register(high, enable, b)
        g.cc_output(g.concat2(low, high), 16, "pair")
        original = deepcopy(g)
        stats = Counter()

        optimized, changed = rewrite_state(g, "pack", stats)

        self.assertTrue(changed)
        self.assertEqual(stats["registers_saved"], 1)
        self.assertEqual(sum(n["kind"] in ("register_bit", "register_word")
                             for n in optimized.nodes), 1)
        rng = random.Random(11)
        cycles = [
            dict(en=rng.randrange(2), a=rng.randrange(256), b=rng.randrange(256))
            for _ in range(200)
        ]
        assert_cycles_equal(self, original, optimized, cycles)

    def test_pack_keeps_registers_with_other_consumers_or_feedback(self):
        for feedback, exposed in ((False, True), (True, False)):
            with self.subTest(feedback=feedback, exposed=exposed):
                g = TCNetlist(optimize=True)
                enable = g.cc_input(1, "en")
                a = g.cc_input(8, "a")
                low = g.register(8)
                high = g.register(8)
                low_data = g.inc(low, 8) if feedback else a
                g.wire_register(low, enable, low_data)
                g.wire_register(high, enable, a)
                pair = g.concat2(low, high)
                if exposed:
                    g.cc_output(low, 8, "low")
                g.cc_output(pair, 16, "pair")

                _, changed = rewrite_state(g, "pack", Counter())

                self.assertFalse(changed)

    def test_write_enable_makes_selected_data_unconditional(self):
        g = TCNetlist(optimize=True)
        enable = g.cc_input(1, "en")
        a = g.cc_input(8, "a")
        q = g.register(8)
        g.wire_register(q, enable, g.mux(enable, q, a, 8))
        g.cc_output(q, 8, "q")
        original = deepcopy(g)
        stats = Counter()

        optimized, changed = rewrite_state(g, "enable", stats)

        self.assertTrue(changed)
        self.assertEqual(stats["write_muxes_folded"], 1)
        self.assertFalse(any(n["kind"] == "mux_word" for n in optimized.nodes))
        rng = random.Random(23)
        cycles = [dict(en=rng.randrange(2), a=rng.randrange(256))
                  for _ in range(200)]
        assert_cycles_equal(self, original, optimized, cycles)

    def test_hold_arm_becomes_part_of_the_write_enable(self):
        for low_holds in (True, False):
            with self.subTest(low_holds=low_holds):
                g = TCNetlist(optimize=True)
                write = g.cc_input(1, "we")
                select = g.cc_input(1, "sel")
                a = g.cc_input(8, "a")
                q = g.register(8)
                arms = (q, a) if low_holds else (a, q)
                g.wire_register(q, write, g.mux(select, *arms, bits=8))
                g.cc_output(q, 8, "q")
                original = deepcopy(g)
                stats = Counter()

                optimized, changed = rewrite_state(g, "enable", stats)

                self.assertTrue(changed)
                self.assertEqual(stats["write_muxes_folded"], 1)
                self.assertFalse(any(n["kind"] == "mux_word" for n in optimized.nodes))
                rng = random.Random(29)
                cycles = [
                    dict(we=rng.randrange(2), sel=rng.randrange(2),
                         a=rng.randrange(256))
                    for _ in range(300)
                ]
                assert_cycles_equal(self, original, optimized, cycles)

    def test_counter_hold_arm_is_not_rewritten_as_a_register_hold(self):
        g = TCNetlist(optimize=True)
        write = g.cc_input(1, "we")
        select = g.cc_input(1, "sel")
        a = g.cc_input(8, "a")
        q = g.counter(8)
        g.wire_counter(q, write, g.mux(select, q, a, 8))
        g.cc_output(q, 8, "q")

        _, changed = rewrite_state(deepcopy(g), "enable", Counter())

        self.assertFalse(changed)

    def test_enabled_increment_becomes_a_native_counter(self):
        g = TCNetlist(optimize=True)
        enable = g.cc_input(1, "en")
        q = g.register(8)
        g.wire_register(q, enable, g.inc(q, 8))
        g.cc_output(q, 8, "q")
        original = deepcopy(g)
        stats = Counter()

        optimized, changed = rewrite_state(g, "counter", stats)

        self.assertTrue(changed)
        self.assertEqual(stats["native_counters"], 1)
        self.assertEqual(sum(n["kind"] == "counter" for n in optimized.nodes), 1)
        self.assertFalse(any(n["kind"] == "inc" for n in optimized.nodes))
        # More than 256 cycles exercises wraparound and alternating stalls.
        cycles = [dict(en=(i // 3) % 2) for i in range(700)]
        assert_cycles_equal(self, original, optimized, cycles)

    def test_shared_increment_remains_available_to_other_consumers(self):
        g = TCNetlist(optimize=True)
        enable = g.cc_input(1, "en")
        q = g.register(8)
        increment = g.inc(q, 8)
        g.wire_register(q, enable, increment)
        g.cc_output(q, 8, "q")
        g.cc_output(increment, 8, "next")

        _, changed = rewrite_state(g, "counter", Counter())

        self.assertFalse(changed)

    def test_simulation_search_combines_pack_and_counter_candidates(self):
        g = TCNetlist(optimize=True)
        enable = g.cc_input(1, "en")
        stall = g.cc_input(1, "stall")
        a = g.cc_input(8, "a")
        b = g.cc_input(8, "b")
        low = g.register(8)
        high = g.register(8)
        count = g.register(4)
        g.wire_register(low, enable, a)
        g.wire_register(high, enable, b)
        g.wire_register(count, g.not1(stall), g.inc(count, 4))
        g.cc_output(g.concat2(low, high), 16, "pair")
        g.cc_output(count, 4, "count")
        original = deepcopy(g)

        optimized = TCOptimizer("fast").run(g)

        trials = optimized.optimizer_report["search"]["trials"]
        accepted = {trial["strategy"] for trial in trials if trial["accepted"]}
        self.assertEqual(accepted, {"pack", "counter"})
        self.assertEqual(sum(n["kind"] == "register_word" for n in optimized.nodes), 1)
        self.assertEqual(sum(n["kind"] == "counter" for n in optimized.nodes), 1)
        rng = random.Random(31)
        cycles = [
            dict(en=rng.randrange(2), stall=rng.randrange(2),
                 a=rng.randrange(256), b=rng.randrange(256))
            for _ in range(400)
        ]
        assert_cycles_equal(self, original, optimized, cycles)


if __name__ == "__main__":
    unittest.main()
