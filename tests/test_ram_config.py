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


class SyncReadModeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        root = Path(cls.scratch.name)
        cls.sync_source = root / "sync_read.v"
        cls.sync_source.write_text("""module sync_read(
            input clk, input we, input [4:0] addr, input [31:0] d,
            output reg [31:0] q = 0);
            reg [31:0] mem[0:31];
            integer i;
            initial for (i = 0; i < 32; i = i + 1) mem[i] = 0;
            always @(posedge clk) begin
                if (we) mem[addr] <= d;
                q <= mem[addr];
            end
        endmodule""", encoding="utf-8")
        cls.pipe_source = root / "sync_pipe.v"
        cls.pipe_source.write_text("""module sync_pipe(
            input clk, input we, input [4:0] addr, input [31:0] d,
            output reg [31:0] q = 0);
            reg [31:0] mem[0:31];
            reg [31:0] first = 0;
            integer i;
            initial for (i = 0; i < 32; i = i + 1) mem[i] = 0;
            always @(posedge clk) begin
                if (we) mem[addr] <= d;
                first <= mem[addr];
                q <= first;
            end
        endmodule""", encoding="utf-8")
        cls.guarded_source = root / "enabled_read.v"
        cls.guarded_source.write_text("""module enabled_read(
            input clk, input we, input en, input [4:0] addr,
            input [31:0] d, output reg [31:0] q = 0);
            reg [31:0] mem[0:31];
            integer i;
            initial for (i = 0; i < 32; i = i + 1) mem[i] = 0;
            always @(posedge clk) begin
                if (we) mem[addr] <= d;
                if (en) q <= mem[addr];
            end
        endmodule""", encoding="utf-8")
        cls.sync_design, cls.sync_top = run_yosys_to_json([str(cls.sync_source)], "sync_read")
        cls.pipe_design, cls.pipe_top = run_yosys_to_json([str(cls.pipe_source)], "sync_pipe")
        cls.guarded_design, cls.guarded_top = run_yosys_to_json(
            [str(cls.guarded_source)], "enabled_read")
        cls.chisel_source = root / "ChiselSyncReadMem.sv"
        cls.chisel_source.write_text("""module ChiselSyncReadMem(
            input clock, input reset, input [5:0] io_addr,
            input [31:0] io_wdata, input io_we, output [31:0] io_rdata);
            reg [31:0] mem [0:63];
            reg [31:0] rdata;
            integer i;
            initial begin
                for (i = 0; i < 64; i = i + 1) mem[i] = 0;
                rdata = 0;
            end
            always @(posedge clock) begin
                rdata <= mem[io_addr];
                if (io_we) begin
                    mem[io_addr] <= io_wdata;
                end
            end
            assign io_rdata = rdata;
        endmodule""", encoding="utf-8")
        cls.chisel_design, cls.chisel_top = run_yosys_to_json(
            [str(cls.chisel_source)], "ChiselSyncReadMem")
        cls.two_source = root / "mixed_sync_read.v"
        cls.two_source.write_text("""module mixed_sync_read(
            input clk, input we0, input we1, input [4:0] a0, input [4:0] a1,
            input [31:0] d0, input [31:0] d1,
            output reg [31:0] q0 = 0, output reg [31:0] q1 = 0);
            reg [31:0] small [0:31];
            reg [31:0] large [0:31];
            integer i;
            initial for (i = 0; i < 32; i = i + 1) begin
                small[i] = 0;
                large[i] = 0;
            end
            always @(posedge clk) begin
                if (we0) small[a0] <= d0;
                if (we1) large[a1] <= d1;
                q0 <= small[a0];
                q1 <= large[a1];
            end
        endmodule""", encoding="utf-8")
        cls.two_design, cls.two_top = run_yosys_to_json(
            [str(cls.two_source)], "mixed_sync_read")
        cls.cirt_source = root / "cirt_registered_address.sv"
        cls.cirt_source.write_text("""module cirt_registered_address(
            input clk, input [4:0] read_addr, input [4:0] write_addr,
            input write_en, input [31:0] write_data, output [31:0] read_data);
            reg [31:0] Memory[0:31];
            reg [4:0] _R0_addr_d0;
            integer i;
            initial begin
                _R0_addr_d0 = 0;
                for (i = 0; i < 32; i = i + 1) Memory[i] = 0;
            end
            always @(posedge clk) _R0_addr_d0 <= read_addr;
            always @(posedge clk) if (write_en) Memory[write_addr] <= write_data;
            assign read_data = Memory[_R0_addr_d0];
        endmodule""", encoding="utf-8")
        cls.cirt_design, cls.cirt_top = run_yosys_to_json(
            [str(cls.cirt_source)], "cirt_registered_address")

    def build(self, design, top, overrides=None):
        options = {} if overrides is None else {"sync_read_overrides": overrides}
        graph, clocks = map_yosys_to_tc(design, top, **options)
        blob, _ = route_and_emit(graph, verbose=False)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        ram, = [part for part in board["components"] if part["kind"] == "ram"]
        registers = sum(part["kind"].startswith("register")
                        for part in board["components"])
        return graph, clocks, blob, board, ram, registers

    def test_parameter_selects_registered_sram_or_native_dram(self):
        for mode, settings, registers in (
                (None, [0, 0, 0], 1), ("sram", [0, 0, 0], 1),
                ("dram", [1, 1, 0], 0)):
            with self.subTest(mode=mode):
                overrides = None if mode is None else {"mem": mode}
                graph, clocks, blob, board, ram, actual_registers = self.build(
                    self.sync_design, self.sync_top, overrides)
                self.assertEqual(ram["settings"], settings)
                self.assertEqual(actual_registers, registers)
                if mode != "dram":
                    continue
                actual = extract_netlist(board, validate_layout(graph, board))
                vectors = [
                    dict(we=1, addr=5, d=0x12345678),
                    dict(we=0, addr=5, d=0),
                    dict(we=1, addr=5, d=0xDEADBEEF),
                    dict(we=0, addr=5, d=0),
                    dict(we=0, addr=6, d=0),
                ]
                # step() reports the register state visible before each clock edge.
                expected = [0, 0, 0x12345678, 0x12345678, 0xDEADBEEF]
                state = {}
                for inputs, value in zip(vectors, expected):
                    result, state, _ = actual.step(inputs, state)
                    self.assertEqual(result["q"], value)
                path = Path(self.scratch.name) / "dram.circuit.data"
                path.write_bytes(blob)
                proof = verify_against_iverilog(
                    [str(self.sync_source)], self.sync_top, graph, str(path), clocks,
                    input_vectors=vectors, routed_netlist=actual)
                self.assertEqual(proof["cycles_verified"], len(vectors))

    def test_dram_mode_folds_two_stage_read_pipeline(self):
        graph, clocks, blob, board, ram, registers = self.build(
            self.pipe_design, self.pipe_top, {"mem": "dram"})
        self.assertEqual(ram["settings"], [1, 2, 0])
        self.assertEqual(registers, 0)
        actual = extract_netlist(board, validate_layout(graph, board))
        vectors = [
            dict(we=1, addr=5, d=0x11223344),
            dict(we=0, addr=5, d=0),
            dict(we=0, addr=5, d=0),
            dict(we=0, addr=5, d=0),
        ]
        state = {}
        for inputs, value in zip(vectors, (0, 0, 0, 0x11223344)):
            result, state, _ = actual.step(inputs, state)
            self.assertEqual(result["q"], value)
        path = Path(self.scratch.name) / "pipe.circuit.data"
        path.write_bytes(blob)
        proof = verify_against_iverilog(
            [str(self.pipe_source)], self.pipe_top, graph, str(path), clocks,
            input_vectors=vectors, routed_netlist=actual)
        self.assertEqual(proof["cycles_verified"], len(vectors))

    def test_explicit_attribute_wins_and_non_exclusive_register_uses_dram_zero(self):
        explicit = deepcopy(self.sync_design)
        explicit["modules"][self.sync_top]["memories"]["mem"]["attributes"]["tc_ram_type"] = "SRAM"
        graph, _, _, board, ram, registers = self.build(
            explicit, self.sync_top, {"mem": "dram"})
        self.assertEqual(ram["settings"], [0, 0, 0])
        self.assertEqual(registers, 1)
        validate_layout(graph, board)

        graph, _, _, board, ram, registers = self.build(
            self.guarded_design, self.guarded_top, {"mem": "dram"})
        self.assertEqual(ram["settings"], [1, 0, 0])
        self.assertEqual(registers, 1)
        actual = extract_netlist(board, validate_layout(graph, board))
        state = {}
        for inputs, value in zip((
                dict(we=1, en=0, addr=5, d=0xA5A5A5A5),
                dict(we=0, en=1, addr=5, d=0),
                dict(we=0, en=1, addr=6, d=0),
                dict(we=0, en=1, addr=5, d=0)), (0, 0, 0xA5A5A5A5, 0)):
            result, state, _ = actual.step(inputs, state)
            self.assertEqual(result["q"], value)

    def test_invalid_sync_read_mode_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "sync_read"):
            map_yosys_to_tc(self.sync_design, self.sync_top,
                            sync_read_overrides={"mem": "async"})

    def test_chisel_style_sync_read_mem_is_recognized(self):
        _, _, _, _, ram, registers = self.build(
            self.chisel_design, self.chisel_top, {"mem": "dram"})
        self.assertEqual(ram["settings"], [1, 1, 0])
        self.assertEqual(registers, 0)

    def test_per_memory_override_selects_only_one_array(self):
        graph, _ = map_yosys_to_tc(
            self.two_design, self.two_top,
            sync_read_overrides={f"{self.two_top}.large": "dram"})
        memories = {node["label"]: node for node in graph.nodes
                    if node["kind"] in ("sram", "sram_bank")}
        self.assertEqual(memories["small"]["kind"], "sram")
        self.assertEqual(memories["large"]["kind"], "sram_bank")
        self.assertEqual(memories["large"]["settings"], [128, 1, 1, 1, 1, 1])
        self.assertEqual(sum(node["kind"] == "register_word" for node in graph.nodes), 1)

        graph, _ = map_yosys_to_tc(
            self.two_design, self.two_top,
            sync_read_overrides={"small": "sram", "large": "dram"})
        memories = {node["label"]: node for node in graph.nodes
                    if node["kind"] in ("sram", "sram_bank")}
        self.assertEqual(memories["small"]["kind"], "sram")
        self.assertEqual(memories["large"]["kind"], "sram_bank")

    def test_cirt_registered_address_read_becomes_native_dram(self):
        graph, clocks, blob, board, ram, registers = self.build(
            self.cirt_design, self.cirt_top, {"Memory": "dram"})
        self.assertEqual(ram["settings"], [1, 0, 0])
        self.assertEqual(registers, 1)  # registered address stays outside DRAM
        bank, = [node for node in graph.nodes if node["kind"] == "sram_bank"]
        self.assertEqual(bank["settings"], [128, 1, 1, 1, 0, 1])
        actual = extract_netlist(board, validate_layout(graph, board))
        vectors = [
            dict(read_addr=3, write_addr=3, write_en=1, write_data=0x11111111),
            dict(read_addr=3, write_addr=3, write_en=1, write_data=0x22222222),
            dict(read_addr=4, write_addr=4, write_en=1, write_data=0x33333333),
            dict(read_addr=4, write_addr=4, write_en=0, write_data=0),
            dict(read_addr=3, write_addr=3, write_en=0, write_data=0),
        ]
        state = {}
        for inputs, value in zip(vectors, (0, 0x11111111, 0x22222222, 0x33333333, 0x33333333)):
            result, state, _ = actual.step(inputs, state)
            self.assertEqual(result["read_data"], value)
        path = Path(self.scratch.name) / "cirt.circuit.data"
        path.write_bytes(blob)
        proof = verify_against_iverilog(
            [str(self.cirt_source)], self.cirt_top, graph, str(path), clocks,
            input_vectors=vectors, routed_netlist=actual)
        self.assertEqual(proof["cycles_verified"], len(vectors))
