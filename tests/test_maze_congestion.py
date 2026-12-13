"""Standalone Maze must route shared trees without another placement backend."""
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from verilog2tc.cli import main
from verilog2tc.equivalence import verify_against_iverilog
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_route import MazeRouter, build_tc_comps, route_and_emit
from verilog2tc.tc_validation import validate_layout
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


FIXTURES = Path(__file__).parent / "fixtures" / "decoder"


class MazeCongestionTests(unittest.TestCase):
    def test_decoder_original_cli_and_readback(self):
        files = [str(FIXTURES / name) for name in ("Decoder.sv", "ImmGen.sv")]
        with TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as log:
            dest = Path(tmp) / "decoder"
            with patch("verilog2tc.tc_route.route_channels", side_effect=AssertionError("backend switch")):
                self.assertEqual(main([*files, "-o", str(dest), "--layout", "maze"]), 0)
            self.assertIn("maze -> maze, whole-circuit fallback=False", log.getvalue())
            path = dest / "circuit.data"
            graph, clocks = map_yosys_to_tc(*run_yosys_to_json(files, "Decoder"))
            validate_layout(graph, parse_circuit_bytes(path.read_bytes(), legacy_fallback=False))
            # Cover the R, I and B decode paths explicitly, including negative immediates.
            instructions = [(f << 12) | code for code in (0x33, 0x13, 0x63) for f in range(8)]
            instructions += [0x40000033, 0x40005033, 0xFFF00013, 0xFE000EE3, 0, 0xFFFFFFFF]
            vectors = [dict(clock=0, reset=0, io_inst=word) for word in instructions]
            result = verify_against_iverilog(files, "Decoder", graph, str(path), clocks, input_vectors=vectors)
            self.assertEqual(result["cycles_verified"], len(vectors))

    def test_shared_bus_is_one_electrical_tree(self):
        graph = TCNetlist("broadcast")
        source = graph.cc_input(8, "bus")
        for i in range(16):
            graph.cc_output(source, 8, f"sink{i}")
        blob, stats = route_and_emit(graph, layout="maze", fallback="strict", verbose=False)
        self.assertEqual(stats["search"]["selected_engine"], "maze")
        self.assertGreater(stats["layout_metrics"]["shared_wire_ratio"], .3)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        self.assertEqual(len(validate_layout(graph, board).nets), 1)
        self.assertEqual(blob, route_and_emit(graph, layout="maze", verbose=False)[0])

    def blocked_grid(self):
        g = TCNetlist("congested")
        blocker = g.cc_input(1, "blocker")
        out = g.cc_output(blocker, 1, "blocker_out")
        signal = g.cc_input(1, "signal")
        dest = g.cc_output(signal, 1, "signal_out")
        places = {blocker: (8, -4), out: (18, 4), signal: (-3, 0), dest: (24, 0)}
        config = LayoutConfig()
        router = MazeRouter(
            g, places,
            config=replace(
                config,
                routing=replace(config.routing, search_budget=16),
            ),
        )
        # Keep the budget-limited search inside the original channel. Without
        # this bound the router can take a legal, long detour and never exercise
        # the rip-up/recovery path under test.
        router.ymin, router.ymax = -4, 4
        router.seed_trial_wires([{"net_id": blocker,
                                  "points": [(11, -4), (11, 0), (15, 0), (15, 4)]}])
        return router, blocker, signal

    def test_frontier_repair_reaches_distant_blocker(self):
        router, _, signal = self.blocked_grid()
        self.assertEqual(router.route_all(0, fanout_first=True), (False, 1))
        self.assertEqual(router.failed_nets, (signal,))
        router, _, _ = self.blocked_grid()
        self.assertEqual(router.route_all(4, fanout_first=True), (True, 0))
        self.assertTrue(router.history)
        self.assertFalse(router.pin_access)
        validate_layout(router.g, {"components": build_tc_comps(router.g, router.positions),
                                   "wires": router.export_wires()})

    def test_locked_blocker_is_never_displaced(self):
        router, blocker, signal = self.blocked_grid()
        original = router.export_wires()
        self.assertEqual(router.route_all(4, locked_nets={blocker}, fanout_first=True), (False, 1))
        self.assertEqual(router.failed_nets, (signal,))
        self.assertEqual(router.export_wires(), original)

    def test_failed_repair_restores_paths_and_all_occupancy(self):
        router, blocker, signal = self.blocked_grid()
        original = router.export_wires()
        tables = (router.h_occ, router.v_occ, router.via_occ)
        before = [dict(table) for table in tables]
        route = router._route_net
        displaced = []

        def reject_displaced(net, source, sinks):
            if net == blocker and not router.net_paths.get(net):
                displaced.append(net)
                return False
            return route(net, source, sinks)

        with patch.object(router, "_route_net", side_effect=reject_displaced):
            self.assertEqual(router.route_all(4, fanout_first=True), (False, 1))
        self.assertTrue(displaced)
        self.assertEqual(router.failed_nets, (signal,))
        self.assertEqual(router.export_wires(), original)
        self.assertEqual(list(tables), before)
