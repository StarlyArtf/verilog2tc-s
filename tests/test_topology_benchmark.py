import unittest

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_topology_benchmark import compare_layouts


class TopologyBenchmarkTests(unittest.TestCase):
    def test_comparison_records_both_layouts_with_measured_metrics(self):
        graph = TCNetlist("comparison")
        a, b = (graph.cc_input(1, label) for label in ("a", "b"))
        value = graph.xor1(graph.and1(a, b), graph.or1(a, b))
        graph.cc_output(value, 1, "y")
        report = compare_layouts(
            graph, LayoutConfig(), layouts=("channels", "topology"),
        )
        self.assertEqual(set(report), {"channels", "topology"})
        for result in report.values():
            self.assertGreater(result["area"], 0)
            self.assertGreaterEqual(result["wire_length"], 0)
            self.assertIn("direct_pin_connections", result)
            self.assertIn("layout_seconds", result)
            self.assertEqual(result["drc"], "pass")
            self.assertEqual(result["lvs"], "pass")
        self.assertTrue(report["topology"]["independent_completion"])
        self.assertFalse(report["topology"]["channels_fallback"])
        self.assertIn("pin_driven", report["topology"]["strategy_counts"])
        self.assertIn("skeleton_driven", report["topology"]["strategy_counts"])
        relative = report["topology"]["relative_to_channels"]
        self.assertIn("area_delta", relative)
        self.assertIn("wire_length_delta", relative)
        self.assertIn("runtime_delta_seconds", relative)

    def test_comparison_can_capture_the_single_exported_result(self):
        graph = TCNetlist("capture")
        graph.cc_output(graph.not1(graph.cc_input(1, "a")), 1, "y")
        captured = []
        compare_layouts(
            graph, LayoutConfig(), layouts=("topology",),
            observer=lambda requested, blob, stats, debug, elapsed: captured.append(
                (requested, blob, stats, debug, elapsed)
            ),
        )
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][0], "topology")
        self.assertTrue(captured[0][1])


if __name__ == "__main__":
    unittest.main()
