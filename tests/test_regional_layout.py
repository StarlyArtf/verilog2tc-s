import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json

from tools.benchmark_topology_builtins import register_bank
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_layout_debug import write_debug
from verilog2tc.tc_route import MazeRouter, route_and_emit
from verilog2tc.tc_validation import validate_layout
from verilog2tc.tc_workshop import check_canvas


def mixed_graph():
    graph = register_bank()
    a, b, c = (graph.cc_input(8, k) for k in "abc")
    value = graph.add(a, b, 8)
    for _ in range(5):
        value = graph.neg(value, 8)
    graph.cc_output(value, 8, "chain_result")
    graph.cc_output(graph.add(graph.xorw(a, c, 8), graph.andw(b, c, 8), 8), 8, "sum")
    graph.cc_output(graph.concat2(graph.ltu(b, c, 8), graph.const(0, 7)), 8, "compare")
    shared = graph.orw(a, b, 8)
    graph.cc_output(graph.neg(shared, 8), 8, "negative")
    graph.cc_output(graph.notw(shared, 8), 8, "inverted")
    return graph


class RegionalLayoutTests(unittest.TestCase):
    def test_shared_grid_and_electrical_ownership(self):
        graph = mixed_graph()
        debug = {}
        blob, stats = route_and_emit(graph, verbose=False, debug=debug)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        validate_layout(graph, board)
        check_canvas(board["components"], board["wires"])
        plan = stats["regional"]
        regions = plan["regions"]
        strategies = {r["strategy"]: r for r in regions}
        self.assertTrue({"chain", "attach", "fork", "join", "shared_pitch", "free"} <= strategies.keys())
        owners = plan["ports"]+[n for r in regions for n in r["nodes"]]
        self.assertEqual(sorted(owners), list(range(len(graph.nodes))))
        self.assertGreater(strategies["chain"]["trials"], 1)
        self.assertEqual(strategies["chain"]["variant"], "folded")
        bank = [board["components"][n]["pos"] for n in strategies["shared_pitch"]["nodes"]]
        self.assertEqual(len({(x2-x, y2-y) for (x,y), (x2,y2) in zip(bank, bank[1:])}), 1)
        self.assertEqual(stats["layout_metrics"]["mandatory_invariant_failures"], 0)
        self.assertFalse(stats["search"]["whole_circuit_fallback"])
        self.assertTrue(plan["maze_accepted"])
        self.assertLessEqual(set(plan["maze_trials"]), set(plan["internal_nets"]))
        self.assertTrue(set(debug["nets"])-set(plan["internal_nets"]))
        for net in plan["maze_accepted"]:
            self.assertTrue(debug["trace"]["global_routes"][net]["local_maze"])
        with TemporaryDirectory() as folder:
            write_debug(Path(folder), debug, graph, layout=True, routing=False, svg=False)
            saved = json.loads((Path(folder)/"regions.json").read_text())
            self.assertEqual(saved["maze_accepted"], plan["maze_accepted"])

    def test_failed_local_routes_retain_legal_channels(self):
        graph = mixed_graph()
        with patch.object(MazeRouter, "_route_net", return_value=False) as search:
            blob, stats = route_and_emit(graph, verbose=False)
        self.assertGreater(search.call_count, 0)
        validate_layout(graph, parse_circuit_bytes(blob, legacy_fallback=False))
        self.assertFalse(stats["search"]["whole_circuit_fallback"])

    def test_fast_avoids_maze_and_explicit_channels_remain_available(self):
        graph = mixed_graph()
        config = ConfigResolver.resolve(mode="auto", cli_overrides={"effort": "fast"}).config
        with patch.object(MazeRouter, "_route_net", side_effect=AssertionError("unexpected search")) as search:
            blob, stats = route_and_emit(graph, config=config, verbose=False)
            self.assertIn("regional", stats)
            self.assertEqual(blob, route_and_emit(graph, config=config, verbose=False)[0])
            self.assertNotIn("regional", route_and_emit(graph, config=config, layout="channels", verbose=False)[1])
            search.assert_not_called()

    def test_thorough_keeps_standard_variant_under_same_backend(self):
        config = ConfigResolver.resolve(mode="auto", cli_overrides={"effort": "thorough"}).config
        debug = {}
        route_and_emit(mixed_graph(), config=config, fallback="local", verbose=False, debug=debug)
        variants = {c["regional"]["candidate_limit"] for c in debug["candidates"] if "regional" in c}
        self.assertEqual(variants, {32, 48})

