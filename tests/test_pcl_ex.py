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
from verilog2tc.tc_geometry import GeometryError, check_geometry, footprint
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import MazeRouter, route_and_emit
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

    def test_pins_are_never_transit_points(self):
        def wire(*points):
            return dict(start=points[0], end=points[-1], points=list(points))

        for ignore in (False, True):
            for kind, x in (("cc_input", 3), ("cc_output", -3)):
                port = dict(kind=kind, pos=(0, 0))
                a, pin, b = (x, -4), (x, 0), (x, 4)
                outside = (2*x, 0)
                with self.subTest(kind=kind, ignore=ignore):
                    check_geometry([port], [wire(outside, pin)], ignore_bodies=ignore)
                    for records in ([wire(a, b)], [wire(a, pin, outside)],
                                    [wire(a, pin), wire(pin, b)], [wire(a, pin), wire(pin, outside)],
                                    [wire((0, -4), (0, 4))]):
                        with self.assertRaises(GeometryError):
                            check_geometry([port], records, ignore_bodies=ignore)
        # The back of an ordinary gate is permeable in PCL-ex, its pin is not.
        part = dict(kind="constant", pos=(0, 0))
        with self.assertRaisesRegex(GeometryError, "passes a pin"):
            check_geometry([part], [wire((0, 0), (3, 0)), wire((3, 0), (6, 0))],
                           ignore_bodies=True)

    def test_fanout_routes_around_an_already_connected_pin(self):
        graph = TCNetlist()
        net = graph.cc_input(1, "a")
        graph.cc_output(net, 1, "b")
        for ignore in (False, True):
            router = MazeRouter(graph, {0: (0, 0), 1: (12, 0)}, ignore_bodies=ignore)
            self.assertIn((0, 0), router.body)
            self.assertIn((12, 0), router.body)
            pin = (3, 0)
            router._commit_vertices(net, [pin, (3, -3)])
            path = router._route_pair(net, {pin, (3, -1)}, (3, 3))
            self.assertIsNotNone(path)
            self.assertNotIn(pin, path)
            self.assertEqual(path[0], (3, -1))
            self.assertTrue(router.body.isdisjoint(path))

    def test_fanout_branches_outside_io_after_readback(self):
        graph = TCNetlist()
        source = graph.cc_input(8, "source")
        for i in range(8):
            graph.cc_output(source, 8, f"out{i}")
        for layout in ("pcl", "pcl-ex"):
            with self.subTest(layout=layout):
                blob, _ = route_and_emit(graph, layout=layout, verbose=False)
                board = parse_circuit_bytes(blob, legacy_fallback=False)
                ends = [w[key] for w in board["wires"] for key in ("start", "end")]
                for c in board["components"]:
                    shape = footprint(c["kind"], c["pos"], c["rot"])
                    for pin in (*shape.inputs, *shape.outputs):
                        self.assertEqual(ends.count(pin), 1)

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

    def test_sweeps_follow_consumers_without_moving_ports(self):
        from verilog2tc.tc_layout_config import LayoutConfig
        from verilog2tc.tc_pcl_ex import _pack
        from verilog2tc.tc_structure import recognize

        graph = TCNetlist()
        source = graph.cc_input(1, "a")
        drivers = [graph.not1(source) for _ in range(5)]
        outputs = [graph.cc_output(v, 1, f"y{i}") for i, v in enumerate(reversed(drivers))]
        args = graph, recognize(graph), LayoutConfig(), (4, 3), True
        before, w, h = _pack(*args)
        after, width, height = _pack(*args, sweeps=4)
        self.assertEqual((width, height), (w, h))
        for i in [source, *outputs]:
            self.assertEqual(before[i], after[i])
        self.assertEqual(sorted(drivers, key=lambda i: after[i][1]), drivers[::-1])

    def test_pass_through_track_is_independent_of_body_origin(self):
        from verilog2tc.tc_pcl_ex_compaction import compact
        from verilog2tc.tc_structure import recognize

        graph = TCNetlist()
        a, b = graph.const(2, 8), graph.const(3, 8)
        y, z = graph.cc_output(a, 8, "y"), graph.cc_output(b, 8, "z")
        positions = {a: (0, -2), b: (10, 0), y: (20, 2), z: (20, -6)}

        def wire(*points):
            return dict(start=points[0], end=points[-1], points=list(points))

        # The first wire crosses the second constant's origin at (10, 0).
        wires = [wire((3, -2), (10, -2), (10, 2), (17, 2)),
                 wire((13, 0), (13, -6), (17, -6))]
        pos, paths = compact(graph, recognize(graph), positions, wires, [0], ignore_bodies=True)
        self.assertNotEqual(pos[b][0], paths[0]["points"][1][0])
        self.assertEqual(footprint("constant", pos[b]).output, paths[1]["start"])
        parts = [dict(kind=n["kind"], pos=pos[n["id"]]) for n in graph.nodes]
        check_geometry(parts, paths, ignore_bodies=True)

    def test_local_repair_reduces_area_and_preserves_connectivity(self):
        from dataclasses import replace
        from verilog2tc.tc_layout_config import LayoutConfig

        graph = chain()
        config = LayoutConfig()
        disabled = replace(config, optimization=replace(
            config.optimization, local_refinement_iterations=0))
        _, original = route_and_emit(graph, layout="pcl-ex", config=disabled, verbose=False)
        blob, refined = route_and_emit(graph, layout="pcl-ex", config=config, verbose=False)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        validate_layout(graph, board, ignore_bodies=True)
        cuts = refined["search"]["packing"][-1]["compaction"]
        repaired = [cut for cut in cuts if "rerouted" in cut]
        self.assertTrue(repaired)
        self.assertTrue(all(cut["after"] < cut["before"] for cut in repaired))
        self.assertLess(refined["width"] * refined["height"], original["width"] * original["height"])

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
