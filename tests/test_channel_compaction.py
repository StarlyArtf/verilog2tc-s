import unittest

from verilog2tc.tc_channel_compaction import compact_channels
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import build_tc_comps
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_validation import validate_layout


class ChannelCompactionTests(unittest.TestCase):
    def test_shortens_empty_aisle_and_preserves_real_terminal_geometry(self):
        graph = TCNetlist()
        source = graph.cc_input(4, "data")
        gate = graph.notw(source, 4)
        target = graph.cc_output(gate, 4, "out")
        positions = {source: (0, 0), gate: (40, 0), target: (80, 0)}
        def line(a,b):
            return {"start":a,"end":b,"points":[a,b],"color":2,"comment":""}
        original = {"components":build_tc_comps(graph,positions), "wires":[
            line((3,0),(39,0)),line((42,0),(77,0)),
        ]}
        context = {"input_gap":9,"output_gap":11,"regions":{}}
        result, cuts, _, _ = compact_channels(graph, recognize(graph), original, context, [])
        after = validate_layout(graph,result)
        self.assertTrue(cuts)
        self.assertLess(after.length,validate_layout(graph,original).length)
        self.assertGreaterEqual(after.footprints[1].inputs[0][0]-after.footprints[0].output[0],9)
        self.assertGreaterEqual(after.footprints[2].inputs[0][0]-after.footprints[1].output[0],11)
        self.assertEqual([c["rot"] for c in original["components"]], [c["rot"] for c in result["components"]])

