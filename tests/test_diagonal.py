"""45-degree v16 routes, independent DRC and PCL-ex-only generation."""
import unittest

from tools.benchmark_topology_builtins import chain
from verilog2tc.tc_architecture import read_architecture
from verilog2tc.tc_binary import build_custom_component_header, parse_circuit_bytes, serialize_circuit_v16
from verilog2tc.tc_diagonal import alternatives, finish_failed, shortcuts
from verilog2tc.tc_geometry import GeometryError, check_geometry
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_metrics import evaluate_layout
from verilog2tc.tc_layout_quality import _unit_edges, _wire_cells
from verilog2tc.tc_route import MazeRouter, build_tc_comps, route_and_emit
from verilog2tc.tc_routing_readback import line_points
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tc_validation import validate_layout


def wire(*points):
    return dict(start=points[0], end=points[-1], points=list(points), color=4, comment="")


def readback(parts, wires):
    blob = serialize_circuit_v16(build_custom_component_header(123), parts, wires)
    return parse_circuit_bytes(blob, legacy_fallback=False)


class DiagonalTests(unittest.TestCase):
    def test_all_quadrants_and_two_electrical_endpoints(self):
        for x in (-6, 6):
            for y in (-6, 6, -4, 4, -8, 8):
                for path in alternatives((0, 0), (x, y)):
                    w = wire(*path)
                    b = readback([], [w])
                    self.assertEqual(b["wires"][0]["points"], path)
                    geo = check_geometry([], b["wires"], allow_diagonal=True)
                    self.assertEqual(geo.nets[0]["endpoints"], {(0, 0), (x, y)})
                    self.assertEqual(geo.length, max(abs(x), abs(y)))
                    self.assertEqual(geo.bends, len(path)-2)
                    self.assertEqual(len(_unit_edges(path)), geo.length)
                    self.assertEqual(len(_wire_cells(path)), geo.length+1)
                    self.assertEqual(line_points(path[0], path[1])[-1], path[1])

    def test_illegal_slopes_crossings_taps_and_overlaps(self):
        d = wire((0, 0), (5, 5))
        for ws in ([wire((0, 0), (4, 5))], [d, wire((1, 1), (3, 3))],
                   [d, wire((0, 5), (5, 0))], [d, wire((0, 4), (4, 0))],
                   [d, wire((2, 2), (2, 5))], [d, wire((1, 3), (5, 3))],
                   [wire((-1, 0), (2, 0)), d]):
            for order in (ws, ws[::-1]):
                with self.assertRaises(GeometryError):
                    check_geometry([], order, allow_diagonal=True)

    def test_body_and_foreign_pin_block_shortcut(self):
        for pos in ((2, 2), (1, 4)):
            with self.assertRaises(GeometryError):
                check_geometry([dict(kind="cc_input", pos=pos)],
                               [wire((0, 0), (8, 8))], allow_diagonal=True)

    def test_fixed_board_rescue_and_no_half_grid_crossing(self):
        g = TCNetlist()
        a = g.cc_input(1, "a")
        g.cc_output(a, 1, "out")
        pos = {0: (0, 0), 1: (12, 6)}
        router = MazeRouter(g, pos, nets=analyze_nets(g))
        router.failed_nets = (a,)
        paths = finish_failed(router)
        self.assertEqual(paths[0]["points"], [(3, 0), (9, 6)])
        board = readback(build_tc_comps(g, pos), paths)
        geo = validate_layout(g, board)
        self.assertEqual(evaluate_layout(board, g, geo)["diagonal_steps"], 6)
        router.body.add((5, 2))
        self.assertIsNone(finish_failed(router))

    def test_bend_is_not_an_electrical_junction(self):
        g = TCNetlist()
        g.cc_output(g.cc_input(1, "a"), 1, "b")
        pos = {0: (0, 0), 1: (14, 5)}
        paths = shortcuts(g, pos, [wire((3, 0), (3, 5)), wire((3, 5), (11, 5))])
        self.assertEqual(len(paths), 1)
        self.assertEqual(len(paths[0]["points"]), 3)
        board = readback(build_tc_comps(g, pos), paths)
        geo = validate_layout(g, board)
        self.assertEqual(geo.nets[0]["endpoints"], {(3, 0), (11, 5)})
        self.assertEqual(geo.length, 8)

    def test_export_targets_and_orthogonal_baseline(self):
        for mode, target in (("pcl-ex", "foundry"), ("pcl-ex", "architecture"),
                             ("maze", "foundry")):
            g = chain()
            blob, stats = route_and_emit(g, layout=mode, target=target, verbose=False)
            b = parse_circuit_bytes(blob, legacy_fallback=False)
            if target == "architecture":
                read_architecture(g, b, ignore_bodies=True)
            else:
                validate_layout(g, b, ignore_bodies=mode == "pcl-ex")
            self.assertEqual(stats["layout_metrics"]["diagonal_steps"] > 0, mode == "pcl-ex")
            self.assertFalse(stats["search"]["whole_circuit_fallback"])
