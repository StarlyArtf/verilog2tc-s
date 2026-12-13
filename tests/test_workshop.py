import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools.benchmark_topology_builtins import chain, register_bank, ripple
from verilog2tc.cli import compile_verilog_to_tc
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import RoutingFailure, route_and_emit
from verilog2tc.tc_validation import validate_layout
from verilog2tc.tc_workshop import WorkshopError, bounds, center, check_canvas


def straight(distance):
    graph = TCNetlist("long")
    a = graph.cc_input(1, "a")
    b = graph.cc_output(a, 1, "b")
    points = [(3, 0), (distance-3, 0)]
    return graph, ({a: (0, 0), b: (distance, 0)}, [
        dict(start=points[0], end=points[-1], points=points, color=4, comment="")
    ])


def config(effort):
    return ConfigResolver.resolve(mode="auto", cli_overrides={"effort": effort}).config


class WorkshopTests(unittest.TestCase):
    def test_exact_fit_repositions_whole_board_before_readback(self):
        graph, placement = straight(1019)
        with patch("verilog2tc.tc_route.route_maze", return_value=placement):
            data, stats = route_and_emit(graph, layout="maze", verbose=False)
        board = parse_circuit_bytes(data, legacy_fallback=False)
        validate_layout(graph, board)
        box = check_canvas(board["components"], board["wires"])
        self.assertEqual(box[::2], (-512, 511))
        self.assertEqual(stats["width"], 1024)
        self.assertEqual(stats["height"], 5)
        self.assertEqual(placement[0][0], (0, 0))

    def test_pins_and_detours_contribute_to_bounds(self):
        part = dict(kind="not_bit", pos=(4, 8), rot=1)
        self.assertEqual(bounds([part], [])[3], 10)
        with self.assertRaisesRegex(WorkshopError, "overflow x=1, y=2"):
            center([part], [dict(points=[(0, 0), (0, 1025), (1024, 1025), (1024, 0)])])
        with self.assertRaisesRegex(WorkshopError, "overflow"):
            check_canvas([{**part, "pos": (0, 511)}], [])

    def test_center_search_respects_io_grid(self):
        ports = [dict(kind="cc_input", pos=(x, 0)) for x in (6, 13)]
        parts, routes, report = center(ports, [dict(points=[(-23, 0), (18, 0)])])
        self.assertNotEqual(report["offset"][0], 2)
        self.assertEqual(len({c["pos"][0]//8 for c in parts}), 2)
        self.assertEqual(routes[0]["start"], routes[0]["points"][0])
        self.assertEqual(check_canvas(parts, routes), report["bounds"])

    def test_overflow_preserves_previous_export(self):
        graph, placement = straight(1020)
        with (
            TemporaryDirectory() as folder,
            patch("verilog2tc.cli.run_yosys_to_json", return_value=({}, graph.name)),
            patch("verilog2tc.cli.map_yosys_to_tc", return_value=(graph, set())),
            patch("verilog2tc.tc_route.route_maze", return_value=placement),
        ):
            output = Path(folder)/"circuit.data"
            output.write_bytes(b"previous")
            with self.assertRaisesRegex(RoutingFailure, "occupied 1025x5, overflow x=1, y=0"):
                compile_verilog_to_tc([], str(output), layout="maze", verbose=False)
            self.assertEqual(output.read_bytes(), b"previous")

    def test_only_adaptive_switches_after_rejection(self):
        graph, placement = straight(1020)
        with patch("verilog2tc.tc_route.route_maze", return_value=placement):
            for policy in ("strict", "local"):
                with self.assertRaises(RoutingFailure):
                    route_and_emit(graph, layout="maze", fallback=policy, verbose=False)
            _, stats = route_and_emit(graph, layout="maze", fallback="adaptive", verbose=False)
        search = stats["search"]
        self.assertTrue(search["whole_circuit_fallback"])
        self.assertIn("overflow", search["attempts"][0]["error"])
        self.assertLess(stats["width"], 1024)

    def test_effort_controls_real_search(self):
        results = []
        for level in ("fast", "normal", "thorough"):
            _, stats = route_and_emit(chain(), config=config(level), verbose=False)
            search = stats["search"]
            results.append([a["engine"] for a in search["attempts"] if "rank" in a])
        self.assertEqual(results[:2], [["maze"], ["topology"]])
        self.assertEqual(len(results[2]), 3)

    def test_fast_columns_preserve_rigid_regions(self):
        for graph in (register_bank(), ripple(4)):
            data, stats = route_and_emit(graph, config=config("fast"), fallback="strict", verbose=False)
            self.assertEqual(stats["search"]["selected_engine"], "channels")
            self.assertEqual(stats["layout_metrics"]["mandatory_invariant_failures"], 0)
            validate_layout(graph, parse_circuit_bytes(data, legacy_fallback=False))

    def test_explicit_level_overrides_file(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)/"layout.json"
            path.write_text('{"schema_version":2,"effort":"thorough"}')
            active = ConfigResolver.resolve(mode="auto", json_path=path,
                                            cli_overrides={"effort":"fast"}).config
            self.assertEqual(active.effort, "fast")
            self.assertEqual(active.optimization, config("fast").optimization)

