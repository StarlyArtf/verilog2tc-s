import unittest

from verilog2tc.tc_binary import build_nets, parse_circuit_bytes
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LAYOUT_MODES, LayoutConfig
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_wire_comments import annotate_wires


class WireCommentTests(unittest.TestCase):
    def test_crossing_is_not_a_junction(self):
        g = TCNetlist()
        a = g.cc_input(8, "data")
        b = g.not1(g.cc_input(1, "en"))
        wires = [dict(start=start, end=end) for start, end in (
            ((0, 0), (4, 0)), ((4, 0), (4, 2)), ((4, 0), (7, 0)), ((2, -1), (2, 1)))]
        annotate_wires(g, wires, {(0, 0): a, (2, -1): b})
        self.assertEqual([w["comment"] for w in wires],
                         ["data (8 bit)"] * 3 + [f"not_bit#{b} (1 bit)"])

    def test_alias_must_cover_entire_wire(self):
        g = TCNetlist()
        x = g.inc(g.cc_input(4, "a"), 4)
        g.signal_bits[x] = (("lo", 0, 0),) + tuple(("bus", 7-i, i) for i in range(4))
        wires = [dict(start=(0, 0), end=(2, 0))]
        annotate_wires(g, wires, {(0, 0): x})
        self.assertEqual(wires[0]["comment"], "bus[4:7] (4 bit)")

    def test_decoder_outputs_survive_serialization(self):
        for mode in (name for name in LAYOUT_MODES if name.startswith("pcl")):
            with self.subTest(mode=mode):
                g = TCNetlist()
                outputs = g.decoder(g.cc_input(2, "sel"))
                for index, node in enumerate(outputs):
                    g.cc_output(node, 1, f"out{index}")
                blob, _ = route_and_emit(g, layout=mode, config=LayoutConfig(wire_comments=True), verbose=False)
                board = parse_circuit_bytes(blob, legacy_fallback=False)
                comments = set()
                for net in build_nets(board["wires"]):
                    names = {w["comment"] for w in net["wires"]}
                    self.assertEqual(len(names), 1)
                    comments.update(names)
                self.assertEqual(comments, {"sel (2 bit)"} |
                                 {f"out{i} (1 bit)" for i in range(4)})
