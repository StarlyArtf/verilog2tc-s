from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from verilog2tc.equivalence import verify_against_iverilog
from verilog2tc.tc_architecture import read_architecture
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_geometry import check_geometry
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
