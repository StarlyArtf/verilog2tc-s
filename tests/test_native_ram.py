from collections import Counter
from copy import deepcopy
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest

from verilog2tc.equivalence import verify_against_iverilog
from verilog2tc.tc_architecture import read_architecture
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_geometry import check_geometry
from verilog2tc.tc_ram import WritePort, _write_chunks
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_validation import extract_netlist, validate_layout
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


class NativeRamTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = "examples/native_ram.v"
        cls.data, cls.top = run_yosys_to_json([cls.source], "native_ram")
        cls.graph, cls.clocks = map_yosys_to_tc(cls.data, cls.top)
        cls.blob, cls.stats = route_and_emit(cls.graph, target="foundry", verbose=False)

    def test_stack_pins_capacity_and_real_wires(self):
        board = parse_circuit_bytes(self.blob, legacy_fallback=False)
        parts = board["components"]
        self.assertEqual(self.stats["components"], len(parts))
        ram, load, store = [c for c in parts if c["kind"] in ("ram", "load_port", "store_port")]
        self.assertEqual(ram["kind"], "ram")
        x, y = ram["pos"]
        self.assertEqual(ram["settings"], [0, 0, 0])
        self.assertEqual((ram["word_size"], ram["buffer_size"], ram["init_data"]), (8, 1024, "zeroes"))
        self.assertEqual((load["kind"], load["pos"], load["word_size"]), ("load_port", (x, y-12), 32))
        self.assertEqual((store["kind"], store["pos"], store["word_size"]), ("store_port", (x, y-10), 32))
        geo = check_geometry(parts, board["wires"])
        endpoints = {p for net in geo.nets for p in net["endpoints"]}
        self.assertTrue({(x-15, y+i) for i in range(-13, -8)} <= endpoints)
        self.assertIn((x+16, y-13), endpoints)
        self.assertEqual(extract_netlist(board, geo).nodes, self.graph.nodes)
        validate_layout(self.graph, board)

    def test_corrupt_socket_capacity_width_and_mode_fail(self):
        for kind, field, value in (("store_port", "pos", (400, 300)), ("ram", "buffer_size", 256),
                                   ("ram", "settings", [1, 2, 0]), ("load_port", "word_size", 8),
                                   ("ram", "init_data", "persistent"), ("ram", "is_little_endian", False)):
            with self.subTest(field=field):
                board = parse_circuit_bytes(self.blob, legacy_fallback=False)
                next(c for c in board["components"] if c["kind"] == kind)[field] = value
                with self.assertRaises((AssertionError, ValueError)):
                    validate_layout(self.graph, board)

    def test_word_addressing_read_before_write_and_hold(self):
        for width in (8, 16, 32, 64):
            data = (1 << width)-1
            with self.subTest(width=width), TemporaryDirectory() as td:
                src = Path(td)/"memory.v"
                src.write_text(Path(self.source).read_text().replace("[31:0]", f"[{width-1}:0]"))
                graph, clocks = map_yosys_to_tc(*run_yosys_to_json([str(src)], self.top))
                self.assertEqual(clocks, {"clk"})
                blob, _ = route_and_emit(graph, verbose=False, target="architecture")
                board = parse_circuit_bytes(blob, legacy_fallback=False)
                actual, _ = read_architecture(graph, board)
                path = Path(td)/"circuit.data"
                path.write_bytes(blob)
                vectors = [dict(we=we, write_addr=w, read_addr=r, data=d) for we, w, r, d in (
                    (1, 255, 255, data), (1, 0, 255, 3), (0, 0, 0, 9),
                    (1, 255, 255, 17), (0, 0, 255, 0), (0, 0, 254, 0))]
                state = {}
                ram = next(n for n in actual.nodes if n["kind"] == "sram")
                for vec, expected in zip(vectors, (0, data, 3, data, 17, 0)):
                    result, state, values = actual.step(vec, state)
                    self.assertEqual(result["q"], expected)
                    self.assertEqual(values[ram["inputs"][1]], vec["read_addr"] * (width // 8))
                proof = verify_against_iverilog([str(src)], self.top, graph, str(path), clocks,
                                                input_vectors=vectors, routed_netlist=actual)
                self.assertEqual(proof["cycles_verified"], len(vectors))

    def test_reject_unsupported_memory_contracts(self):
        for error in ("mask", "positive-edge", "zero initialization", "duplicate write PORTID", "power-of-two"):
            design = deepcopy(self.data)
            module = design["modules"][self.top]
            cells = module["cells"]
            write = next(c for c in cells.values() if c["type"].startswith("$memwr"))
            if error == "mask":
                write["connections"]["EN"][0] = "0"
            elif error == "positive-edge":
                write["parameters"]["CLK_POLARITY"] = "0"
            elif error == "zero initialization":
                next(c for c in cells.values() if c["type"].startswith("$meminit"))["connections"]["DATA"][0] = "1"
            elif error == "duplicate write PORTID":
                cells["other_write"] = deepcopy(write)
            else:
                module["memories"]["mem"]["size"] = 255
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                map_yosys_to_tc(design, self.top)

    def test_feedback_write_uses_previous_word(self):
        with TemporaryDirectory() as td:
            src = Path(td)/"counter.v"
            src.write_text("""module tally(input clk, input [3:0] a, output [7:0] q);
                reg [7:0] m[0:15];
                assign q=m[a];
                always @(posedge clk) m[a] <= q+1;
            endmodule""")
            graph, _ = map_yosys_to_tc(*run_yosys_to_json([str(src)], "tally"))
            blob, _ = route_and_emit(graph, verbose=False)
            board = parse_circuit_bytes(blob, legacy_fallback=False)
            validate_layout(graph, board)
            state = {}
            for address, expected in ((1, 0), (1, 1), (2, 0), (1, 2)):
                result, state, _ = graph.step({"a": address}, state)
                self.assertEqual(result["q"], expected)


class MaskedRamTests(unittest.TestCase):
    def compact_layout(self, source, top):
        graph, clocks = map_yosys_to_tc(*run_yosys_to_json([source], top))
        blob, _ = route_and_emit(graph, target="architecture", verbose=False)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        actual, _ = read_architecture(graph, board)
        return graph, clocks, blob, board, actual

    def verify(self, source, top, graph, clocks, vectors):
        blob, _ = route_and_emit(graph, target="foundry", verbose=False)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        validate_layout(graph, board)
        sources = [source] if isinstance(source, str) else list(source)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "circuit.data"
            path.write_bytes(blob)
            return verify_against_iverilog(
                sources, top, graph, str(path), clocks, input_vectors=vectors,
            )

    def test_byte_mask_preserves_untouched_bytes(self):
        source = "tests/masked_ram.v"
        top = "masked_ram"
        graph, clocks, blob, board, actual = self.compact_layout(source, top)
        parts = board["components"]
        self.assertEqual(sum(c["kind"] == "ram" for c in parts), 1)
        self.assertEqual(sum(c["kind"] == "load_port" for c in parts), 1)
        stores = [c for c in parts if c["kind"] == "store_port"]
        self.assertEqual([c["word_size"] for c in stores], [8, 8, 8, 8])

        vectors = []
        expected = []
        base = 0x11223344
        write_data = 0xAABBCCDD
        cases = (
            (0x0, base),
            (0x1, 0x112233DD),
            (0x2, 0x1122CC44),
            (0x4, 0x11BB3344),
            (0x8, 0xAA223344),
            (0x5, 0x11BB33DD),
            (0xA, 0xAA22CC44),
            (0xF, write_data),
        )
        for mask, value in cases:
            vectors.append(dict(we=1, mask=0xF, addr=31, wdata=base))
            vectors.append(dict(we=0, mask=0, addr=31, wdata=0))
            self.assertEqual(actual.step(vectors[-2], {})[0]["rdata"], 0)
            expected.append(base)
            vectors.append(dict(we=1, mask=mask, addr=31, wdata=write_data))
            vectors.append(dict(we=0, mask=0, addr=31, wdata=0))
            expected.append(value)

        state = {}
        reads = [value for index, value in enumerate(expected)]
        read_index = 0
        for vector in vectors:
            result, state, _ = actual.step(vector, state)
            if vector["we"] == 0:
                self.assertEqual(result["rdata"], reads[read_index], vector)
                read_index += 1
        self.assertEqual(read_index, len(reads))
        proof = self.verify(source, top, graph, clocks, vectors)
        self.assertEqual(proof["cycles_verified"], len(vectors))

    def test_write_enable_run_packing(self):
        def chunks(enable):
            write = {"connections": {"EN": enable}}
            return _write_chunks("mem", "write", write, len(enable))

        self.assertEqual(chunks(["1"] * 32), [WritePort("write", 0, 32)])
        self.assertEqual(chunks(["0"] * 32), [])
        self.assertEqual(
            chunks(["7"] * 24 + ["0"] * 8),
            [WritePort("write", 0, 16), WritePort("write", 16, 8)],
        )
        self.assertEqual(
            chunks(["7"] * 8 + ["9"] * 8 + ["7"] * 16),
            [WritePort("write", 0, 8), WritePort("write", 8, 8),
             WritePort("write", 16, 16)],
        )

    def test_halfword_ports_are_merged_and_independent(self):
        source = "tests/masked_ram_halfword.v"
        top = "masked_ram_halfword"
        graph, clocks, blob, board, actual = self.compact_layout(source, top)
        stores = [c for c in board["components"] if c["kind"] == "store_port"]
        self.assertEqual([c["word_size"] for c in stores], [16, 16])
        vectors = [
            dict(we=1, mask=3, addr=5, wdata=0x11223344),
            dict(we=0, mask=0, addr=5, wdata=0),
            dict(we=1, mask=1, addr=5, wdata=0xAABBCCDD),
            dict(we=0, mask=0, addr=5, wdata=0),
            dict(we=1, mask=2, addr=5, wdata=0x10203040),
            dict(we=0, mask=0, addr=5, wdata=0),
        ]
        expected = [0, 0x11223344, 0x11223344, 0x1122CCDD,
                    0x1122CCDD, 0x1020CCDD]
        state = {}
        for vector, value in zip(vectors, expected):
            result, state, _ = actual.step(vector, state)
            self.assertEqual(result["rdata"], value)
        proof = self.verify(source, top, graph, clocks, vectors)
        self.assertEqual(proof["cycles_verified"], len(vectors))

    def test_64_bit_dynamic_byte_mask(self):
        source = "tests/masked_ram_loop.v"
        top = "masked_ram_loop"
        graph, clocks, blob, board, actual = self.compact_layout(source, top)
        stores = [c for c in board["components"] if c["kind"] == "store_port"]
        self.assertEqual([c["word_size"] for c in stores], [8] * 8)
        vectors = [
            dict(we=1, mask=0xFF, addr=2, wdata=0x1122334455667788),
            dict(we=0, mask=0, addr=2, wdata=0),
            dict(we=1, mask=0x81, addr=2, wdata=0x8877665544332211),
            dict(we=0, mask=0, addr=2, wdata=0),
        ]
        state = {}
        expected = [0, 0x1122334455667788,
                    0x1122334455667788, 0x8822334455667711]
        for vector, value in zip(vectors, expected):
            result, state, _ = actual.step(vector, state)
            self.assertEqual(result["rdata"], value)
        proof = self.verify(source, top, graph, clocks, vectors)
        self.assertEqual(proof["cycles_verified"], len(vectors))

    def test_randomized_dynamic_mask_differential(self):
        source = "tests/masked_ram_loop.v"
        top = "masked_ram_loop"
        graph, clocks, _, board, actual = self.compact_layout(source, top)
        seed = 0x5EEDC0DE
        rng = random.Random(seed)
        vectors = [
            dict(we=1, mask=0x00, addr=0, wdata=0xFFFF_FFFF_FFFF_FFFF),
            dict(we=1, mask=0xFF, addr=0, wdata=0x0123_4567_89AB_CDEF),
            dict(we=0, mask=0, addr=0, wdata=0),
            dict(we=1, mask=0xA5, addr=15, wdata=0xFEDC_BA98_7654_3210),
            dict(we=0, mask=0, addr=15, wdata=0),
        ]
        for _ in range(256):
            vectors.append(dict(
                we=rng.getrandbits(1),
                mask=rng.getrandbits(8),
                addr=rng.getrandbits(4),
                wdata=rng.getrandbits(64),
            ))

        state_ir = {}
        state_actual = {}
        for index, vector in enumerate(vectors):
            ir_out, state_ir, _ = graph.step(vector, state_ir)
            actual_out, state_actual, _ = actual.step(vector, state_actual)
            self.assertEqual(
                ir_out, actual_out,
                f"random seed {seed:#x}, cycle {index}, inputs {vector}",
            )
        proof = self.verify(source, top, graph, clocks, vectors)
        self.assertEqual(proof["cycles_verified"], len(vectors), f"random seed {seed:#x}")

    def test_chisel_style_flattened_memory(self):
        sources = [
            "tests/chisel_memory/Memory.sv",
            "tests/chisel_memory/mem_64x32.sv",
        ]
        top = "Memory"
        graph, clocks = map_yosys_to_tc(*run_yosys_to_json(sources, top))
        ram_labels = [n["label"] for n in graph.nodes
                      if n["kind"] in ("sram", "sram_bank")]
        self.assertTrue(any("mem_ext.Memory" in label for label in ram_labels))
        blob, _ = route_and_emit(graph, target="architecture", verbose=False)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        actual, _ = read_architecture(graph, board)
        stores = [c for c in board["components"] if c["kind"] == "store_port"]
        self.assertEqual([c["word_size"] for c in stores], [8, 8, 8, 8])
        seed = 0xC41E51
        rng = random.Random(seed)
        vectors = [
            dict(write_enable=1, write_mask=0xF, addr=0, write_data=0x11223344),
            dict(write_enable=0, write_mask=0, addr=0, write_data=0),
            dict(write_enable=1, write_mask=0x5, addr=63, write_data=0xAABBCCDD),
            dict(write_enable=0, write_mask=0, addr=63, write_data=0),
        ]
        for _ in range(128):
            vectors.append(dict(
                write_enable=rng.getrandbits(1),
                write_mask=rng.getrandbits(4),
                addr=rng.getrandbits(6),
                write_data=rng.getrandbits(32),
            ))
        proof = self.verify(sources, top, graph, clocks, vectors)
        self.assertEqual(proof["cycles_verified"], len(vectors), f"random seed {seed:#x}")

    def test_16_bit_ram_byte_mask_and_depth_edges(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "masked16.v"
            source.write_text("""module masked16(
                input clk, input we, input [1:0] mask,
                input [7:0] addr, input [15:0] d, output [15:0] q);
                reg [15:0] mem[0:255];
                integer i;
                initial for (i=0; i<256; i=i+1) mem[i]=0;
                assign q=mem[addr];
                always @(posedge clk) if (we) begin
                    if (mask[0]) mem[addr][7:0] <= d[7:0];
                    if (mask[1]) mem[addr][15:8] <= d[15:8];
                end
            endmodule""", encoding="utf-8")
            graph, clocks, _, board, actual = self.compact_layout(str(source), "masked16")
            ram, = [c for c in board["components"] if c["kind"] == "ram"]
            self.assertEqual(ram["buffer_size"], 512)
            stores = [c for c in board["components"] if c["kind"] == "store_port"]
            self.assertEqual([c["word_size"] for c in stores], [8, 8])
            vectors = [
                dict(we=1, mask=3, addr=0, d=0xA55A),
                dict(we=0, mask=0, addr=0, d=0),
                dict(we=1, mask=1, addr=255, d=0x00FF),
                dict(we=0, mask=0, addr=255, d=0),
                dict(we=1, mask=2, addr=255, d=0xAA00),
                dict(we=0, mask=0, addr=255, d=0),
            ]
            expected = [0, 0xA55A, 0, 0x00FF, 0x00FF, 0xAAFF]
            state = {}
            for vector, value in zip(vectors, expected):
                result, state, _ = actual.step(vector, state)
                self.assertEqual(result["q"], value)
            proof = self.verify(str(source), "masked16", graph, clocks, vectors)
            self.assertEqual(proof["cycles_verified"], len(vectors))

    def test_big_endian_halfword_addresses(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "masked_be.v"
            source.write_text("""module masked_be(
                input clk, input we, input [1:0] mask,
                input [4:0] addr, input [31:0] d, output [31:0] q);
                (* tc_little_endian = 0 *) reg [31:0] mem[0:31];
                integer i;
                initial for (i=0; i<32; i=i+1) mem[i]=0;
                assign q=mem[addr];
                always @(posedge clk) if (we) begin
                    if (mask[0]) mem[addr][15:0] <= d[15:0];
                    if (mask[1]) mem[addr][31:16] <= d[31:16];
                end
            endmodule""", encoding="utf-8")
            graph, clocks, blob, board, actual = self.compact_layout(str(source), "masked_be")
            stores = [c for c in board["components"] if c["kind"] == "store_port"]
            self.assertEqual([c["word_size"] for c in stores], [16, 16])
            vectors = [
                dict(we=1, mask=3, addr=7, d=0x11223344),
                dict(we=0, mask=0, addr=7, d=0),
                dict(we=1, mask=1, addr=7, d=0xAABBCCDD),
                dict(we=0, mask=0, addr=7, d=0),
                dict(we=1, mask=2, addr=7, d=0x10203040),
                dict(we=0, mask=0, addr=7, d=0),
            ]
            expected = [0, 0x11223344, 0x11223344, 0x1122CCDD,
                        0x1122CCDD, 0x1020CCDD]
            state = {}
            for vector, value in zip(vectors, expected):
                result, state, _ = actual.step(vector, state)
                self.assertEqual(result["q"], value)
            proof = self.verify(str(source), "masked_be", graph, clocks, vectors)
            self.assertEqual(proof["cycles_verified"], len(vectors))

    def test_overlapping_write_ports_keep_priority(self):
        source = "tests/masked_ram_priority.v"
        top = "masked_ram_priority"
        graph, clocks, blob, board, actual = self.compact_layout(source, top)
        stores = [c for c in board["components"] if c["kind"] == "store_port"]
        self.assertEqual([c["word_size"] for c in stores], [8, 8, 8])
        vectors = [
            dict(we_a=1, we_b=1, mask_a=1, mask_b=3, addr=9,
                 data_a=0xAABBCCDD, data_b=0x11223344),
            dict(we_a=0, we_b=0, mask_a=0, mask_b=0, addr=9, data_a=0, data_b=0),
            dict(we_a=1, we_b=1, mask_a=1, mask_b=1, addr=9,
                 data_a=0x000000AA, data_b=0x00005500),
            dict(we_a=0, we_b=0, mask_a=0, mask_b=0, addr=9, data_a=0, data_b=0),
        ]
        expected = [0, 0x3344, 0x3344, 0x3300]
        state = {}
        for vector, value in zip(vectors, expected):
            result, state, _ = actual.step(vector, state)
            self.assertEqual(result["rdata"], value)
        seed = 0xC0111D3
        rng = random.Random(seed)
        for _ in range(128):
            vectors.append(dict(
                we_a=rng.getrandbits(1), we_b=rng.getrandbits(1),
                mask_a=rng.getrandbits(1), mask_b=rng.getrandbits(2),
                addr=9, data_a=rng.getrandbits(32), data_b=rng.getrandbits(32),
            ))
        proof = self.verify(source, top, graph, clocks, vectors)
        self.assertEqual(proof["cycles_verified"], len(vectors), f"random seed {seed:#x}")

    def test_all_zero_mask_and_constant_partial_write(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "zero_mask.v"
            source.write_text("""module zero_mask(
                input clk, input we, input [4:0] addr, input [31:0] d,
                output [31:0] q);
                reg [31:0] mem[0:31];
                integer i;
                initial for (i=0; i<32; i=i+1) mem[i]=0;
                assign q=mem[addr];
                always @(posedge clk) if (1'b0) mem[addr] <= d;
            endmodule""", encoding="utf-8")
            graph, _, blob, board, actual = self.compact_layout(str(source), "zero_mask")
            self.assertEqual(sum(c["kind"] == "store_port" for c in board["components"]), 0)
            for _ in range(3):
                result, _, _ = actual.step(dict(we=1, addr=4, d=0xFFFF), {})
                self.assertEqual(result["q"], 0)

    def test_full_word_fast_path_keeps_single_store(self):
        graph, _ = map_yosys_to_tc(*run_yosys_to_json(
            ["examples/native_ram.v"], "native_ram",
        ))
        self.assertEqual(len(graph.nodes), 17)
        self.assertEqual(sum(n["kind"] == "sram" for n in graph.nodes), 1)
        self.assertEqual(sum(n["kind"] == "sram_read" for n in graph.nodes), 0)
        self.assertEqual(sum(n["kind"] == "sram_write" for n in graph.nodes), 0)
        blob, stats = route_and_emit(graph, target="foundry", verbose=False)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        self.assertEqual(sum(c["kind"] == "ram" for c in board["components"]), 1)
        self.assertEqual(sum(c["kind"] == "load_port" for c in board["components"]), 1)
        self.assertEqual(sum(c["kind"] == "store_port" for c in board["components"]), 1)
        self.assertEqual(stats["components"], len(board["components"]))

    def test_masked_ram_resource_budget(self):
        graph, _ = map_yosys_to_tc(*run_yosys_to_json(
            ["tests/masked_ram.v"], "masked_ram",
        ))
        kinds = Counter(n["kind"] for n in graph.nodes)
        self.assertEqual(len(graph.nodes), 31)
        self.assertEqual(kinds["mux_word"], 0)
        self.assertEqual(kinds["and_bit"], 0)
        self.assertEqual(kinds["switch_word"], 1)
        self.assertEqual(kinds["static_indexer"], 8)
        self.assertEqual(kinds["sram_write"], 4)

        blob, stats = route_and_emit(
            graph, layout="pcl", target="architecture", verbose=False,
        )
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        self.assertEqual(len(board["components"]), 31)
        self.assertLessEqual(len(board["wires"]), 80)
        self.assertLessEqual(stats["layout_metrics"]["wire_length"], 700)
        self.assertLessEqual(stats["layout_metrics"]["wire_crossings"], 36)
        self.assertLessEqual(stats["area"], 6200)

    def test_per_bit_mask_is_diagnosed(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "bit_mask.v"
            source.write_text("""module bit_mask(
                input clk, input we, input mask, input [4:0] addr,
                input [31:0] d, output [31:0] q);
                reg [31:0] mem[0:31];
                initial mem[0]=0;
                assign q=mem[addr];
                always @(posedge clk) if (we && mask) mem[addr][0] <= d[0];
            endmodule""", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "per-bit masked writes are unsupported"):
                map_yosys_to_tc(*run_yosys_to_json([str(source)], "bit_mask"))

    def test_synchronous_read_keeps_read_before_write_order(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "sync_read.v"
            source.write_text("""module sync_read(
                input clk, input we, input [1:0] mask,
                input [4:0] addr, input [31:0] d,
                output reg [31:0] q);
                reg [31:0] mem[0:31];
                integer i;
                initial for (i=0; i<32; i=i+1) mem[i]=0;
                initial q=0;
                always @(posedge clk) q <= mem[addr];
                always @(posedge clk) if (we) begin
                    if (mask[0]) mem[addr][15:0] <= d[15:0];
                    if (mask[1]) mem[addr][31:16] <= d[31:16];
                end
            endmodule""", encoding="utf-8")
            graph, clocks, _, board, actual = self.compact_layout(str(source), "sync_read")
            self.assertEqual(sum(c["kind"] == "store_port" for c in board["components"]), 2)
            vectors = [
                dict(we=1, mask=3, addr=11, d=0x11223344),
                dict(we=1, mask=1, addr=11, d=0xAABBCCDD),
                dict(we=0, mask=0, addr=11, d=0),
                dict(we=1, mask=2, addr=11, d=0x10203040),
                dict(we=0, mask=0, addr=11, d=0),
                dict(we=0, mask=0, addr=11, d=0),
            ]
            state = {}
            expected = [0, 0, 0x11223344, 0x1122CCDD, 0x1122CCDD, 0x1020CCDD]
            for vector, value in zip(vectors, expected):
                result, state, _ = actual.step(vector, state)
                self.assertEqual(result["q"], value)
            proof = self.verify(str(source), "sync_read", graph, clocks, vectors)
            self.assertEqual(proof["cycles_verified"], len(vectors))



class MultiportRamTests(unittest.TestCase):
    source = Path("examples/multiport_ram.v")
    top = "multiport_ram"

    def test_two_writers_priority_and_shared_reads(self):
        design, top = run_yosys_to_json([str(self.source)], self.top)
        # JSON key order must not determine write priority.
        module = design["modules"][top]
        module["cells"] = dict(reversed(list(module["cells"].items())))
        graph, clocks = map_yosys_to_tc(design, top)
        blob, stats = route_and_emit(graph, target="architecture", verbose=False)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        parts = board["components"]
        self.assertEqual(len(parts), stats["components"])
        ram, = [p for p in parts if p["kind"] == "ram"]
        x, y = ram["pos"]
        ports = [p for p in parts if p["kind"] in ("load_port", "store_port")]
        self.assertEqual([(p["kind"], p["pos"]) for p in ports], [
            ("load_port", (x, y-17)), ("load_port", (x, y-15)),
            ("store_port", (x, y-13)), ("store_port", (x, y-10))])
        actual, _ = read_architecture(graph, board)
        vectors = [dict(we_a=a, we_b=b, ra=r, rb=s, wa=w, wb=t, da=d, db=e)
                   for a, b, r, s, w, t, d, e in (
                       (1, 1, 0, 31, 0, 31, 11, 22),
                       (1, 1, 31, 0, 0, 0, 33, 44),
                       (0, 0, 0, 0, 0, 0, 55, 66),
                       (1, 0, 0, 31, 31, 31, 77, 88),
                       (0, 0, 31, 0, 0, 0, 0, 0))]
        state = {}
        for vec, (a, b) in zip(vectors, [(0, 0), (22, 11), (44, 44), (44, 22), (77, 44)]):
            outputs, state, _ = actual.step(vec, state)
            self.assertEqual(outputs, dict(qa=a, qb=b))
        with TemporaryDirectory() as td:
            path = Path(td)/"circuit.data"
            path.write_bytes(blob)
            proof = verify_against_iverilog([str(self.source)], top, graph, str(path), clocks,
                                            input_vectors=vectors, routed_netlist=actual)
            self.assertEqual(proof["cycles_verified"], len(vectors))
        ports[0]["pos"] = (x, y-25)
        with self.assertRaises((AssertionError, ValueError)):
            read_architecture(graph, board)

    def test_asymmetric_ports_and_widths(self):
        for reads, writes, width in [(2, 1, 8), (1, 2, 16), (3, 2, 32), (2, 2, 64)]:
            with self.subTest(reads=reads, writes=writes), TemporaryDirectory() as td:
                rtl = self.source.read_text().replace("[31:0]", f"[{width-1}:0]")
                if reads == 1:
                    rtl = rtl.replace("qb = mem[rb]", "qb = qa")
                if reads == 3:
                    rtl = rtl.replace("qb = mem[rb]", "qb = mem[rb] ^ mem[wa]")
                if writes == 1:
                    rtl = rtl.replace("if (we_b) mem[wb] <= db;", "")
                src = Path(td)/"memory.v"
                src.write_text(rtl)
                graph, clocks = map_yosys_to_tc(*run_yosys_to_json([str(src)], self.top))
                blob, _ = route_and_emit(graph, verbose=False)
                board = parse_circuit_bytes(blob, legacy_fallback=False)
                kinds = [c["kind"] for c in board["components"]]
                self.assertEqual(kinds.count("ram"), 1)
                self.assertEqual(kinds.count("load_port"), reads)
                self.assertEqual(kinds.count("store_port"), writes)
                for part in board["components"]:
                    if part["kind"] in ("load_port", "store_port"):
                        self.assertEqual(part["word_size"], width)
                    if part["kind"] == "ram":
                        self.assertEqual(part["buffer_size"], 32 * (width // 8))
                validate_layout(graph, board)
                path = Path(td)/"circuit.data"
                path.write_bytes(blob)
                vectors = [dict(we_a=1, we_b=1, ra=1, rb=2, wa=1, wb=2,
                                da=(1 << (width-1)) | i, db=(1 << width)-1-i)
                           for i in range(6)]
                verify_against_iverilog([str(src)], self.top, graph, str(path), clocks,
                                        input_vectors=vectors)

    def test_independent_banks_with_feedback(self):
        with TemporaryDirectory() as td:
            src = Path(td)/"banks.v"
            src.write_text("""module banks(input clk, input [3:0] a, b,
                output [7:0] x, y, z, w);
                reg [7:0] m[0:15], n[0:15];
                assign x=m[a];
                assign y=m[b];
                assign z=n[a];
                assign w=n[b];
                always @(posedge clk) begin
                    m[a] <= y + 8'd1;
                    n[a] <= w + 8'd3;
                end
            endmodule""")
            graph, _ = map_yosys_to_tc(*run_yosys_to_json([str(src)], "banks"))
            blob, _ = route_and_emit(graph, verbose=False)
            board = parse_circuit_bytes(blob, legacy_fallback=False)
            self.assertEqual(sum(c["kind"] == "ram" for c in board["components"]), 2)
            actual = extract_netlist(board, validate_layout(graph, board))
            state = {}
            for a, b, x, y in [(1, 1, 0, 0), (2, 1, 0, 1), (1, 2, 1, 2), (1, 1, 3, 3)]:
                result, state, _ = actual.step(dict(a=a, b=b), state)
                self.assertEqual(result, dict(x=x, y=y, z=3*x, w=3*y))
