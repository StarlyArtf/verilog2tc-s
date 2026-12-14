"""PCL-ex is the explicit pass-through layout backend."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tools.benchmark_topology_builtins import chain, register_bank, ripple
from verilog2tc.cli import compile_verilog_to_tc
from verilog2tc.tc_architecture import read_architecture
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_pcl_ex import check_boundary
from verilog2tc.tc_geometry import GeometryError, check_geometry
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_validation import validate_layout


class PclExTests(unittest.TestCase):
    def test_opt_in_only_and_smaller_real_board(self):
        for make in (chain, register_bank, ripple):
            with self.subTest(design=make.__name__):
                g = make()
                blob, stats = route_and_emit(g, layout="pcl-ex",
                                             fallback="adaptive", verbose=False)
                board = parse_circuit_bytes(blob, legacy_fallback=False)
                with self.assertRaises(GeometryError):
                    validate_layout(g, board)
                geo = validate_layout(g, board, ignore_bodies=True)
                check_boundary(board["components"], geo.footprints, board["wires"])
                metrics = stats["layout_metrics"]
                self.assertGreater(metrics["body_contacts"]["overlapping_body_cells"], 0)
                self.assertGreater(metrics["body_contacts"]["wire_cells_in_body"], 0)
                self.assertEqual(metrics["mandatory_invariant_failures"], 0)
                self.assertEqual(stats["search"]["selected_engine"], "pcl-ex")
                self.assertFalse(stats["search"]["whole_circuit_fallback"])

    def test_pcl_ex_does_not_disable_electrical_or_port_constraints(self):
        def wire(a, b):
            return {"start": a, "end": b, "points": [a, b]}
        body = {"kind": "constant", "pos": (0, 0)}
        through = [wire((-4, 0), (2, 0))]
        with self.assertRaises(GeometryError):
            check_geometry([body], through)
        check_geometry([body], through, ignore_bodies=True)
        for parts, wires in (
            ([body, body], []),
            ([body], [wire((1, 0), (5, 0))]),
            ([], [wire((0, 0), (4, 0)), wire((1, 0), (5, 0))]),
            ([dict(kind="cc_input", pos=(0, 0)), dict(kind="cc_input", pos=(1, 1))], []),
        ):
            with self.assertRaises(GeometryError):
                check_geometry(parts, wires, ignore_bodies=True)
        g = chain()
        blob, _ = route_and_emit(g, layout="pcl-ex", verbose=False)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        with self.assertRaisesRegex(AssertionError, "LVS"):
            validate_layout(g, dict(board, wires=[]), ignore_bodies=True)

    def test_unused_carry_pins_remain_electrical_obstacles(self):
        add = dict(kind="add", pos=(0, 0))
        for rot, start, end in ((0, (0, -2), (0, -5)), (0, (-2, 2), (3, 2)),
                                (1, (1, -1), (3, 1))):
            wire = dict(start=start, end=end, points=[start, end])
            with self.assertRaises(GeometryError):
                check_geometry([dict(add, rot=rot)], [wire], allow_diagonal=True, ignore_bodies=True)
        # The ordinary output of an ON component must not land on carry-in.
        with self.assertRaises(GeometryError):
            check_geometry([add, dict(kind="on", pos=(-1, -2))], [], ignore_bodies=True)
        with self.assertRaises(GeometryError):
            check_geometry([add, dict(add, pos=(0, 4))], [], ignore_bodies=True)

    def test_packed_add_chain(self):
        graph = TCNetlist()
        x, y = graph.cc_input(8, "x"), graph.cc_input(8, "y")
        for _ in range(4):
            x = graph.add(x, y, 8)
        graph.cc_output(x, 8, "sum")
        blob, _ = route_and_emit(graph, layout="pcl-ex", verbose=False)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        validate_layout(graph, board, ignore_bodies=True)

    def test_large_flat_design_uses_pcl_guided_geometry(self):
        graph = TCNetlist()
        values = [graph.cc_input(1, f"x[{i}]") for i in range(8)]
        for _ in range(32):
            values = [graph.not1(value) for value in values]
        for i, value in enumerate(values):
            graph.cc_output(value, 1, f"y[{i}]")
        blob, stats = route_and_emit(graph, layout="pcl-ex", verbose=False)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        geometry = validate_layout(graph, board, ignore_bodies=True)
        check_boundary(board["components"], geometry.footprints, board["wires"])
        trial = stats["search"]["packing"][0]
        self.assertEqual(trial["fallback"], "pcl")
        self.assertTrue(trial["routed"])
        self.assertTrue(trial["ignore_component_bodies"])

    def test_architecture_requires_explicit_relaxation(self):
        g = chain()
        blob, _ = route_and_emit(g, layout="pcl-ex", target="architecture", verbose=False)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        with self.assertRaises(GeometryError):
            read_architecture(g, board)
        read_architecture(g, board, ignore_bodies=True)

    def test_cli_verification_and_diagnostics(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "gates.v"
            source.write_text("module gates(input [3:0] a, b, c, output [3:0] y); "
                              "assign y = ((a ^ b) + c) & (a | c); endmodule")
            for target in ("foundry", "architecture"):
                folder = Path(tmp) / target
                stats = compile_verilog_to_tc([str(source)], str(folder), layout="pcl-ex",
                                              target=target, layout_debug=True, verbose=False,
                                              verify=True, cycles=16)
                self.assertEqual(stats["verification"]["cycles_verified"], 16)
                validation = json.loads((folder / "layout_debug/validation.json").read_text())
                self.assertTrue(validation["ok"])
                self.assertTrue(validation["ignore_component_bodies"])
                self.assertEqual(validation["body_contacts"], stats["layout_metrics"]["body_contacts"])

    def test_removed_blackbox_modes_are_rejected(self):
        for mode in ("blackbox", "blackbox-extreme"):
            with self.subTest(mode=mode):
                with self.assertRaises(ValueError):
                    route_and_emit(chain(), layout=mode, verbose=False)
