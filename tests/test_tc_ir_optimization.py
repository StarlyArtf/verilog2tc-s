import unittest

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tech_map import map_yosys_to_tc


class OptimizationTests(unittest.TestCase):
    def test_constant_slice_and_concat_use_native_constants(self):
        g = TCNetlist(optimize=True)
        bit = g.slice(g.const(6, 3), 1, 1)
        word = g.concat2(bit, g.const(2, 2))
        self.assertEqual(g.nodes[bit]["kind"], "on")
        self.assertEqual(g.nodes[g.const(0, 1)]["kind"], "off")
        self.assertEqual(word, g.const(5, 3))
        self.assertNotEqual(bit, g.const(1, 1, dedup=False))
        self.assertEqual(g.nodes[g.const(1, 1, label="bit")]["label"], "bit")

    def test_identity_rules_preserve_output_width(self):
        g = TCNetlist(optimize=True)
        x = g.cc_input(8, "x")
        narrow = g.add(x, g.const(0, 2), 2)
        g.cc_output(narrow, 2, "narrow")
        self.assertEqual(g.out_width(narrow), 2)
        self.assertEqual(g.step({"x": 255})[0], {"narrow": 3})
        self.assertEqual(g.add(x, g.const(0, 8), 8), x)
        self.assertEqual(g.andw(x, g.const(255, 8), 8), x)
        self.assertEqual(g.mul(x, g.const(0, 8), 8), g.const(0, 8))
        self.assertEqual(g.neg(g.neg(x, 8), 8), x)
        self.assertEqual(g.notw(g.notw(x, 8), 8), x)
        self.assertEqual(g.eq(x, x, 8), g.const(1, 1))

    def test_bit_mux_specializes_each_constant_arm(self):
        g = TCNetlist(optimize=True)
        s = g.cc_input(1, "s")
        x = g.cc_input(1, "x")
        off, on = g.const(0, 1), g.const(1, 1)
        self.assertEqual(g.mux(off, x, on), x)
        self.assertEqual(g.mux(s, x, x), x)
        self.assertEqual(g.mux(s, off, on), s)
        self.assertEqual(g.mux(s, on, off), g.not1(s))
        self.assertEqual(g.mux(s, x, on), g.or1(x, s))
        self.assertEqual(g.mux(s, off, x), g.and1(s, x))
        self.assertEqual(g.mux(s, on, x), g.or1(g.not1(s), x))
        self.assertEqual(g.mux(s, x, off), g.and1(g.not1(s), x))

    def test_combination_cache_preserves_order_and_state_identity(self):
        g = TCNetlist(optimize=True)
        x = g.cc_input(4, "x")
        y = g.cc_input(4, "y")
        self.assertEqual(g.eq(x, y, 4), g.eq(y, x, 4))
        self.assertNotEqual(g.concat2(x, y), g.concat2(y, x))
        self.assertNotEqual(g.register(4, label="r"), g.register(4, label="r"))
        self.assertNotEqual(g.const(1, 1, label="named"), g.const(1, 1, label="named"))

    def test_mapper_preserves_aliases_and_origins_and_names_register_by_q(self):
        def port(direction, *bits):
            return {"direction": direction, "bits": list(bits)}

        mod = {
            "ports": {"clk": port("input", 2), "a": port("input", 3),
                      "q": port("output", 4), "x": port("output", 5), "y": port("output", 6)},
            "cells": {
                "$auto$ff.cc:337:slice$8": {
                    "type": "$dff", "connections": {"CLK": [2], "D": [3], "Q": [4]},
                },
                "$first": {"type": "$not", "connections": {"A": [3], "Y": [5]}},
                "$second": {"type": "$not", "connections": {"A": [3], "Y": [6]}},
            },
            "netnames": {
                "stage.value": {"bits": [4]},
                "x": {"bits": [5], "attributes": {"tc_group": "alpha"}},
                "y": {"bits": [6], "attributes": {"tc_group": "beta"}},
            },
        }
        graph, _ = map_yosys_to_tc({"modules": {"top": mod}}, "top")
        reg, = (node for node in graph.nodes if node["kind"] == "register_bit")
        gates = [node for node in graph.nodes if node["kind"] == "not_bit"]
        self.assertEqual(len(gates), 1)
        gate = gates[0]
        self.assertEqual(reg["label"], "stage.value")
        self.assertEqual(graph.provenance[reg["id"]]["cell"], "$auto$ff.cc:337:slice$8")
        self.assertEqual(graph.signal_bits[gate["id"]], (("x", 0, 0), ("y", 0, 0)))
        origin = graph.provenance[gate["id"]]
        self.assertEqual({origin["cell"], *(item["cell"] for item in origin["origins"])},
                         {"$first", "$second"})
        self.assertEqual(origin["net_hints"], {"x": {"tc_group": "alpha"},
                                              "y": {"tc_group": "beta"}})

    def test_mapper_never_fuses_constant_decodes(self):
        cells = {}
        ports = {"sel": {"direction": "input", "bits": [2, 3]}}
        for value in range(4):
            ports[f"d{value}"] = {"direction": "output", "bits": [10 + value]}
            cells[f"eq{value}"] = {
                "type": "$eq",
                "connections": {
                    "A": [2, 3],
                    "B": [str((value >> pin) & 1) for pin in range(2)],
                    "Y": [10 + value],
                },
            }
        graph, _ = map_yosys_to_tc(
            {"modules": {"top": {"ports": ports, "cells": cells}}},
            "top",
        )
        kinds = [node["kind"] for node in graph.nodes]
        self.assertEqual(kinds.count("equal"), 4)
        self.assertFalse(any(kind.startswith("decoder_") for kind in kinds))

