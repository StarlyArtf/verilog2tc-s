import json
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from verilog2tc.cli import main
from verilog2tc.tc_binary import parse_circuit_v16


class CommandShortcutsTests(unittest.TestCase):
    def test_short_flat_flags_match_existing_flags(self):
        common = ["test.v", "-o", "out"]
        with patch("verilog2tc.cli.compile_verilog_to_tc") as compile_board:
            longhand = common + ["--verify", "--cycles", "42", "--layout", "channels",
                                 "--layout-style", "compact", "--layout-debug",
                                 "--routing-debug", "--export-svg"]
            shorthand = common + ["-v", "-n", "42", "-l", "channels", "-s", "compact", "--debug"]
            self.assertEqual(main(longhand), 0)
            original = compile_board.call_args
            self.assertEqual(main(shorthand), 0)
            self.assertEqual(compile_board.call_args, original)

    def test_layout_legacy_name_is_rejected(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            main(["test.v", "-o", "out", "--layout", "legacy"])

    def test_topology_layout_shortcut_is_available(self):
        with patch("verilog2tc.cli.compile_verilog_to_tc") as compile_board:
            self.assertEqual(main(["test.v", "-o", "out", "-l", "topology"]), 0)
            self.assertEqual(compile_board.call_args.kwargs["layout"], "topology")
            self.assertTrue(compile_board.call_args.kwargs["topology_feedback"])

    def test_removed_topology_feedback_flag_is_rejected(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            main(["test.v", "-o", "out", "-l", "topology", "--topology-feedback"])

    def test_default_export_is_flat_foundry(self):
        with patch("verilog2tc.cli.compile_verilog_to_tc") as compile_board:
            self.assertEqual(main(["test.v", "-o", "out"]), 0)
            default = compile_board.call_args
            self.assertEqual(default.kwargs["target"], "foundry")
            self.assertEqual(main(["test.v", "-o", "out", "--target", "foundry",
                                   "--hierarchy", "flat"]), 0)
            self.assertEqual(compile_board.call_args, default)

    def test_sync_read_mode_is_forwarded_to_flat_compiler(self):
        with patch("verilog2tc.cli.compile_verilog_to_tc") as compile_board:
            self.assertEqual(main([
                "test.v", "-o", "out",
                "--sync-read-memory", "small=sram",
                "--sync-read-memory", "top.large=dram",
            ]), 0)
            self.assertNotIn("sync_read", compile_board.call_args.kwargs)
            self.assertEqual(compile_board.call_args.kwargs["sync_read_overrides"],
                             {"small": "sram", "top.large": "dram"})

    def test_hierarchy_defaults_to_foundry_component(self):
        design = {"modules": {"top": {
            "ports": {"a": {"direction": "input", "bits": [2]},
                      "y": {"direction": "output", "bits": [3]}},
            "cells": {"inv": {"type": "$not", "connections": {"A": [2], "Y": [3]}}},
        }}}
        with TemporaryDirectory() as scratch, \
                patch("verilog2tc.cli.run_yosys_to_json", return_value=(design, "top")):
            output = Path(scratch) / "package"
            self.assertEqual(main(["test.v", "-o", str(output), "--hierarchy", "preserve", "-q"]), 0)
            manifest = json.loads((output / "hierarchy.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["top_kind"], "foundry")
            self.assertNotIn("architecture", manifest)
            self.assertEqual(manifest["top_file"], "schematics/foundry/verilog2tc/top/top/circuit.data")

    def test_architecture_target_exports_test_board(self):
        design = {"modules": {"top": {
            "ports": {"a": {"direction": "input", "bits": [2]},
                      "y": {"direction": "output", "bits": [3]}},
            "cells": {"inv": {"type": "$not", "connections": {"A": [2], "Y": [3]}}},
        }}}
        with TemporaryDirectory() as scratch, \
                patch("verilog2tc.cli.run_yosys_to_json", return_value=(design, "top")):
            output = Path(scratch) / "package"
            self.assertEqual(main(["test.v", "-o", str(output), "--hierarchy", "preserve",
                                   "--target", "architecture", "-q"]), 0)
            manifest = json.loads((output / "hierarchy.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["top_kind"], "architecture")
            self.assertEqual(manifest["architecture"], manifest["top_file"])

    def test_preserved_hierarchy_uses_requested_pcl_backend(self):
        design = {"modules": {
            "top": {
                "ports": {"a": {"direction": "input", "bits": [2]},
                          "b": {"direction": "input", "bits": [3]},
                          "y": {"direction": "output", "bits": [5]}},
                "cells": {
                    "child": {"type": "child", "connections": {"a": [2], "y": [4]}},
                    "xor": {"type": "$xor", "connections": {"A": [4], "B": [3], "Y": [5]}},
                },
            },
            "child": {
                "ports": {"a": {"direction": "input", "bits": [2]},
                          "y": {"direction": "output", "bits": [3]}},
                "cells": {"inv": {"type": "$not", "connections": {"A": [2], "Y": [3]}}},
            },
        }}
        with TemporaryDirectory() as scratch, \
                patch("verilog2tc.cli.run_yosys_to_json", return_value=(design, "top")):
            for layout in ("pcl", "pcl-ex"):
                with self.subTest(layout=layout):
                    output = Path(scratch) / layout
                    self.assertEqual(main([
                        "test.v", "-o", str(output), "--hierarchy", "preserve",
                        "--target", "architecture", "-l", layout, "--effort", "fast", "-q",
                    ]), 0)
                    manifest = json.loads((output / "hierarchy.json").read_text(encoding="utf-8"))
                    prefix = "pcl-0" if layout == "pcl" else "pcl-ex"
                    self.assertTrue(manifest["top_layout"]["layout"].startswith(prefix))
                    child = manifest["definitions"]["child"]
                    self.assertTrue(child["layout"]["layout"].startswith(prefix))
                    for filename in (manifest["top_file"], child["file"]):
                        board = parse_circuit_v16(str(output / filename))
                        for wire in board["wires"]:
                            self.assertTrue(all(
                                a[0] == b[0] or a[1] == b[1]
                                for a, b in zip(wire["points"], wire["points"][1:])
                            ))

    def test_reroute_subcommand_dispatches_to_existing_entry(self):
        with patch("verilog2tc.structured_routing.run") as reroute:
            self.assertEqual(main(["reroute", "before/circuit.data", "after", "-r",
                                   "test.v", "-t", "alu", "-n", "32", "-f"]), 0)
            reroute.assert_called_once_with(Path("before/circuit.data"), Path("after"),
                                            rtl=[Path("test.v")], top="alu", cycles=32,
                                            ablation=False, clock=None)

    def test_compact_infers_metadata_and_keeps_explicit_override(self):
        with TemporaryDirectory() as scratch, patch("verilog2tc.tc_channel_compaction.run") as compact:
            circuit = Path(scratch) / "circuit.data"
            metadata = circuit.parent / "layout_debug"
            metadata.mkdir()
            self.assertEqual(main(["compact", str(circuit), "out", "-x", "8"]), 0)
            compact.assert_called_once_with(circuit, Path("out"), metadata, [], None, (8, 4))
            self.assertEqual(main(["compact", str(circuit), "out", "--metadata", "other"]), 0)
            self.assertEqual(compact.call_args.args[2], Path("other"))

