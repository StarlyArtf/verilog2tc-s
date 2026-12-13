import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.benchmark_topology_builtins import fanout
from tools.feedback_fixtures import mixed_cases
from verilog2tc.tc_adaptive_topology import strategy_for
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_congestion import (
    analyze_congestion,
    congestion_svg,
)
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_debug import write_debug
from verilog2tc.tc_layout_feedback import FeedbackLevel, run_feedback
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_route import route_and_emit


def _compile(graph):
    blob, _ = route_and_emit(graph, layout="topology", verbose=False)
    return parse_circuit_bytes(blob, legacy_fallback=False)


class CongestionTests(unittest.TestCase):
    def test_report_uses_real_readback_wires_and_deterministic_hotspots(self):
        graph = fanout()
        board = _compile(graph)
        one = analyze_congestion(graph, board, bucket_size=20)
        two = analyze_congestion(graph, board, bucket_size=20)
        self.assertEqual(one, two)
        self.assertGreater(one["wire_edges"], 0)
        self.assertTrue(one["buckets"])
        self.assertGreaterEqual(one["max_pressure"], 0)
        self.assertEqual(one["crossings"], sum(item["crossings"] for item in one["buckets"]))
        ranked = sorted(
            one["buckets"],
            key=lambda item: (-item["pressure"], -item["crossings"],
                              -item["channel_ratio"], item["y"], item["x"]),
        )[:16]
        ranked = ranked[:len(one["hotspots"])]
        self.assertEqual(
            [(item["x"], item["y"]) for item in one["hotspots"]],
            [(item["x"], item["y"]) for item in ranked],
        )

    def test_channel_overflow_is_localized_in_the_heatmap(self):
        graph = fanout()
        board = _compile(graph)
        baseline = analyze_congestion(graph, board, bucket_size=20)
        x0, y0, x1, y1 = baseline["bounds"]
        demand = ({
            "channel_id": "proof-channel",
            "axis": 0,
            "low": x0,
            "high": min(x1, x0+20),
            "along": (y0, y1),
            "required_capacity": 4,
            "available_capacity": 1,
            "overflow": (0,),
            "cause": "CHANNEL_CAPACITY_EXCEEDED",
        },)
        report = analyze_congestion(graph, board, demand=demand, bucket_size=20)
        self.assertEqual(report["channel_overflow_count"], 1)
        marked = [item for item in report["buckets"] if item["channels"]]
        self.assertTrue(marked)
        self.assertTrue(any(item["level"] == "critical" for item in marked))
        self.assertTrue(all(any(channel["channel_id"] == "proof-channel"
                                for channel in item["channels"]) for item in marked))

    def test_heatmap_svg_and_debug_artifacts_are_written(self):
        graph = fanout()
        board = _compile(graph)
        report = analyze_congestion(graph, board, bucket_size=20)
        svg = congestion_svg(report)
        self.assertIn("<svg", svg)
        self.assertIn("pressure=", svg)
        debug = {
            "logical_board": board,
            "trace": {},
            "nets": {},
            "adaptive_topology": {"congestion_after": report},
        }
        with TemporaryDirectory() as folder:
            write_debug(Path(folder), debug, graph, layout=False, routing=False, svg=True)
            self.assertTrue((Path(folder)/"congestion_heatmap.json").is_file())
            self.assertTrue((Path(folder)/"congestion_heatmap.svg").is_file())

    def test_feedback_trace_contains_before_after_and_selected_pressure(self):
        graph, _ = mixed_cases()
        board = _compile(graph)
        result, trace = run_feedback(
            graph, board, board, LayoutConfig(), FeedbackLevel.G, limit=1,
        )
        self.assertIn("congestion", trace)
        for key in ("before", "after", "delta", "selected"):
            self.assertIn(key, trace["congestion"])
        self.assertGreater(trace["congestion"]["before"]["wire_edges"], 0)
        self.assertGreaterEqual(trace["congestion"]["after"]["max_pressure"], 0)

    def test_large_topology_scope_gets_bounded_feedback_not_fast_skip(self):
        graph = TCNetlist("large_shared")
        source = graph.cc_input(1, "source")
        for index in range(60):
            value = graph.not1(source)
            graph.cc_output(value, 1, f"y{index}")
        config = LayoutConfig()
        self.assertGreater(len(graph.nodes), config.topology.flat_leaf_component_limit)
        self.assertEqual(strategy_for(graph, config)[0], "local_routing_feedback")
        fast = replace(config, effort="fast")
        self.assertEqual(strategy_for(graph, fast)[0], "stable")


if __name__ == "__main__":
    unittest.main()
