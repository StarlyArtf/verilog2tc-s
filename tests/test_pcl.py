from pathlib import Path
import unittest

from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_pcl import plan_products, _spacing
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tc_validation import validate_layout
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


class PclTests(unittest.TestCase):
    def layout(self, graph):
        debug = {}
        blob, stats = route_and_emit(graph, layout="pcl", verbose=False, debug=debug)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        validate_layout(graph, board)
        self.assertTrue(stats["layout"].startswith("pcl-"))
        return board, debug["trace"]["pcl"]

    def test_intermediate_trunk(self):
        g = TCNetlist("shared")
        a, b = (g.cc_input(1, name) for name in ("a", "b"))
        shared = g.and1(a, b)
        for name, value in (("x", g.or1(shared, a)), ("y", g.xor1(shared, b)),
                            ("z", g.not1(shared))):
            g.cc_output(value, 1, name)
        board, trace = self.layout(g)
        self.assertIn(shared, trace["routed_trunks"])
        self.assertEqual(board, self.layout(g)[0])

    def test_register_loop(self):
        g = TCNetlist("feedback")
        data = g.cc_input(8, "data")
        r = g.register(8)
        g.wire_register(r, g.const(1, 1), g.add(data, r, 8))
        g.cc_output(r, 8, "q")
        self.layout(g)

    def test_decoder(self):
        g = TCNetlist("decoder")
        for index, value in enumerate(g.decoder(g.cc_input(2, "in"))):
            g.cc_output(value, 1, f"out{index}")
        self.layout(g)

    def test_native_memory_stacks(self):
        for top in ("multiport_ram", "native_dram", "native_ram"):
            with self.subTest(top=top):
                source = Path("examples") / f"{top}.v"
                graph, _ = map_yosys_to_tc(*run_yosys_to_json([str(source)], top))
                board, trace = self.layout(graph)
                self.assertEqual(trace["direction"], "right")
                parts = board["components"]
                ram, = [c for c in parts if c["kind"] == "ram"]
                for c in parts:
                    if c["kind"] in ("load_port", "store_port"):
                        self.assertEqual(c["pos"][0], ram["pos"][0])
                    elif c["kind"] in ("mux_word", "concatenator_2"):
                        self.assertLess(c["pos"][0], ram["pos"][0])


    def test_register_bank_and_shared_feedback(self):
        g = TCNetlist("writeback")
        src = g.cc_input(16, "data")
        enable = g.cc_input(1, "en")
        regs = [g.register(16, label=f"r{i}") for i in range(8)]
        data = g.add(regs[0], src, 16)
        for i, node in enumerate(regs):
            g.instance_paths[node] = (f"registers[{i}]",)
            g.wire_register(node, enable, data)
            g.cc_output(node, 16, f"q{i}")
        board, trace = self.layout(g)
        self.assertIn(data, trace["routed_trunks"])
        self.assertIn(tuple(regs), trace["register_banks"])
        pts = [board["components"][r]["pos"] for r in regs]
        self.assertEqual(len({(x-a,y-b) for (a,b),(x,y) in zip(pts, pts[1:])}), 1)
        info = next(p for p in trace["products"] if p["source"] == data)
        self.assertTrue(any(t["feedback"] for t in info["consumers"]))
        plan = plan_products(g, analyze_nets(g))
        self.assertLess(info["trunk_stage"], plan.rank[regs[0]])
        self.assertGreater(plan.rank[data], plan.rank[regs[0]])

    def test_spacing_tracks_cut_pressure(self):
        config = ConfigResolver.resolve(mode="pcl").config
        def get_plan(count):
            g = TCNetlist("pressure")
            for i in range(count):
                src = g.cc_input(8, f"a{i}")
                g.cc_output(src, 8, f"q{i}")
            return plan_products(g, analyze_nets(g))
        small, large = get_plan(2), get_plan(80)
        base, clear = _spacing(small, config, 0)
        gap, expanded = _spacing(large, config, 0)
        self.assertGreater(gap, base)
        self.assertGreater(expanded[0], clear[0])
        self.assertGreater(expanded[0], expanded[max(expanded)])
        large.connected = True
        tighter, reduced = _spacing(large, config, 2)
        self.assertLess(tighter, gap)
        self.assertLess(reduced[0], expanded[0])
        large.pressure[0] += 2
        _, retried = _spacing(large, config, 2)
        self.assertEqual(retried[0] - reduced[0], 2)
        self.assertEqual(retried[max(retried)], reduced[max(reduced)])

    def test_feedback_only_taps_stay_with_consumers(self):
        g = TCNetlist("feedback_bus")
        src = g.cc_input(16, "value")
        en = g.cc_input(1, "enable")
        regs = [g.register(16) for _ in range(8)]
        for i, r in enumerate(regs):
            g.instance_paths[r] = (f"bank[{i}]",)
        value = src
        for r in regs:
            value = g.add(value, r, 16)
        for r in regs:
            g.wire_register(r, en, value)
        g.cc_output(value, 16, "q")
        plan = plan_products(g, analyze_nets(g))
        self.assertEqual(len({plan.rank[r] for r in regs}), 1)
        self.assertLess(plan.trunks[value][0], plan.rank[regs[0]])
        self.assertTrue(all(back for p in plan.products if p.source == value
                            for n, _, back in p.taps if n in regs))
        self.layout(g)
