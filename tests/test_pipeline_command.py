from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from verilog2tc.cli import main


class PipelineCommandTests(unittest.TestCase):
    def test_pipeline_uses_constructive_debug_artifacts_and_verifies_final_board(self):
        with TemporaryDirectory() as scratch:
            output = Path(scratch) / "out"
            with (patch("verilog2tc.cli.compile_verilog_to_tc") as compile_board,
                  patch("verilog2tc.structured_routing.run") as reroute,
                  patch("verilog2tc.tc_channel_compaction.run") as compact):
                compiled = output / "01_compiled" / "circuit.data"
                routed = output / "02_rerouted"
                finished = output / "03_compacted"
                compile_board.return_value = {
                    "output_path": str(compiled), "top_module": "alu", "clock_ports": ["clk"],
                }

                def save_compacted(source, destination, *args, **kwargs):
                    self.assertFalse((output / "circuit.data").exists())
                    destination.mkdir()
                    (destination / "circuit.data").write_bytes(b"final")

                compact.side_effect = save_compacted
                self.assertEqual(main(["pipeline", "alu.v", "-o", str(output), "-v", "-n", "32"]), 0)
                options = compile_board.call_args.kwargs
                self.assertEqual(options["layout"], "constructive")
                self.assertTrue(options["layout_debug"] and options["routing_debug"] and options["export_svg"])
                self.assertEqual(reroute.call_args.args, (compiled, routed))
                self.assertIs(reroute.call_args.kwargs["config"], options["layout_config"])
                self.assertFalse(reroute.call_args.kwargs["ablation"])
                self.assertEqual(compact.call_args.args, (routed / "circuit.data", finished,
                    routed / "layout_debug", ["alu.v"], "alu", (6, 4)))
                self.assertEqual(compact.call_args.kwargs, {"cycles": 32, "clock_ports": {"clk"}})
                self.assertEqual((output / "circuit.data").read_bytes(), b"final")

    def test_pipeline_leaves_an_existing_output_directory_alone(self):
        with TemporaryDirectory() as scratch, patch("verilog2tc.cli.compile_verilog_to_tc") as compile_board:
            output = Path(scratch)
            existing = output / "circuit.data"
            existing.write_bytes(b"existing")
            self.assertEqual(main(["pipeline", "alu.v", "-o", str(output)]), 1)
            compile_board.assert_not_called()
            self.assertEqual(existing.read_bytes(), b"existing")

