from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from verilog2tc.equivalence import verify_against_iverilog
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_ram import read_word, write_word
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_validation import validate_layout, extract_netlist
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


class RamConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = "examples/native_dram.v"
        cls.design, cls.top = run_yosys_to_json([cls.source], "native_dram")
        cls.simple, cls.simple_top = run_yosys_to_json(["examples/multiport_ram.v"], "multiport_ram")

    def test_pipeline_folds_and_preserves_rtl(self):
        graph, clocks = map_yosys_to_tc(self.design, self.top)
        self.assertFalse(any(n["kind"].startswith("register") for n in graph.nodes))
        blob, _ = route_and_emit(graph, verbose=False)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        body, = [c for c in board["components"] if c["kind"] == "ram"]
        self.assertEqual(body["settings"], [1, 3, 0])
        self.assertFalse(body["is_little_endian"])
        validate_layout(graph, board)
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"circuit.data"
            path.write_bytes(blob)
            vectors = [dict(ra=3, wa=3, data=(1 << 63)+i, we=int(i < 4)) for i in range(10)]
            verify_against_iverilog([self.source], self.top, graph, str(path), clocks,
                                    input_vectors=vectors)
        for bad in ([0, 3, 0], [1, 32, 0], [1, 2, 0]):
            body["settings"] = bad
            with self.assertRaises((ValueError, AssertionError)):
                validate_layout(graph, board)

    def test_attribute_limits(self):
        for key, value in (("tc_ram_type", "OTHER"), ("tc_pipeline_depth", 32),
                           ("tc_ram_type", "SRAM"), ("tc_little_endian", 2)):
            with self.subTest(key=key, value=value):
                design = deepcopy(self.design)
                attrs = design["modules"][self.top]["memories"]["mem"]["attributes"]
                attrs[key] = value
                with self.assertRaises(ValueError):
                    map_yosys_to_tc(design, self.top)
        with patch("verilog2tc.tc_ram.physical_bytes", return_value=128):
            with self.assertRaisesRegex(ValueError, "physical memory"):
                map_yosys_to_tc(self.design, self.top)

    def test_multiport_latency_extremes(self):
        for latency in (0, 31):
            design = deepcopy(self.simple)
            attrs = design["modules"][self.simple_top]["memories"]["mem"]["attributes"]
            attrs.update(tc_ram_type="DRAM", tc_pipeline_depth=latency)
            if latency:
                with self.assertWarnsRegex(UserWarning, "adds 31"):
                    graph, _ = map_yosys_to_tc(design, self.simple_top)
            else:
                graph, _ = map_yosys_to_tc(design, self.simple_top)
            blob, _ = route_and_emit(graph, verbose=False)
            board = parse_circuit_bytes(blob, legacy_fallback=False)
            actual = extract_netlist(board, validate_layout(graph, board))
            state = {}
            for i in range(latency+3):
                inputs = dict(ra=1, rb=2, wa=1, wb=2, da=42, db=93, we_a=1, we_b=1)
                result, state, _ = actual.step(inputs, state)
                expected = (42, 93) if i > latency else (0, 0)
                self.assertEqual((result["qa"], result["qb"]), expected)

    def test_mixed_width_byte_order(self):
        for little, expected in [(0, 0x1122), (1, 0x3344)]:
            state = {}
            write_word(state, 1, 0, 32, little, 0x11223344)
            self.assertEqual(read_word(state, 1, 0, 16, little), expected)
            write_word(state, 1, 2, 16, little, 0xFFFF)
            self.assertEqual(read_word(state, 1, 0, 32, little),
                             0xFFFF3344 if little else 0x1122FFFF)

    @patch("verilog2tc.tc_ram.physical_bytes", return_value=16 << 30)
    def test_address_above_four_gib(self, _):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"large.v"
            path.write_text("""module large_ram(input clk, we, input [29:0] a,
                input [63:0] d, output [63:0] q);
                reg [63:0] mem[0:1073741823];
                assign q = mem[a];
                always @(posedge clk) if (we) mem[a] <= d;
            endmodule""")
            graph, _ = map_yosys_to_tc(*run_yosys_to_json([str(path)], "large_ram"))
            blob, _ = route_and_emit(graph, verbose=False)
            board = parse_circuit_bytes(blob, legacy_fallback=False)
            self.assertEqual([p["buffer_size"] for p in board["components"] if p["kind"] == "ram"],
                             [1 << 32, 1 << 32])
            actual = extract_netlist(board, validate_layout(graph, board))
            state = {}
            for a, data, expected in [(0, 11, 0), (1 << 29, 22, 0), (0, 0, 11), (1 << 29, 0, 22)]:
                result, state, _ = actual.step(dict(a=a, we=int(data != 0), d=data), state)
                self.assertEqual(result["q"], expected)
