import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from verilog2tc.cli import main
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_layout_debug import write_debug


class ConfigEntryPointTests(unittest.TestCase):
    def _config_document(self, root):
        path = Path(root) / "layout.json"
        path.write_text(json.dumps({
            "schema_version": 2,
            "geometry": {"preferred_component_gap": 9},
            "placement": {"local_search_radius": 31},
            "topology": {"consumer_similarity_threshold": 0.6},
        }), encoding="utf-8")
        return path

    def test_normal_compile_uses_resolved_config_and_explicit_cli_intent(self):
        with tempfile.TemporaryDirectory() as root, \
                patch("verilog2tc.cli.compile_verilog_to_tc") as compile_board:
            config_path = self._config_document(root)
            self.assertEqual(main([
                "test.v", "-o", "out", "-l", "topology",
                "-c", str(config_path), "--objective", "compact",
                "--effort", "fast", "--layout-seed", "77",
            ]), 0)
            options = compile_board.call_args.kwargs
            resolved = options["config_metadata"]
            self.assertIs(options["layout_config"], resolved.config)
            self.assertEqual(resolved.config.objective, "compact")
            self.assertEqual(resolved.config.geometry.preferred_component_gap, 9)
            self.assertEqual(resolved.config.placement.local_search_radius, 31)
            self.assertEqual(resolved.config.optimization.seed, 77)
            self.assertEqual(resolved.sources["objective"], "cli:objective")

    def test_channels_debug_marks_topology_only_override_unused(self):
        resolved = ConfigResolver.resolve(
            mode="channels",
            cli_overrides={"objective": "compact"},
        )
        resolved.usage.mark("objective")
        with tempfile.TemporaryDirectory() as root:
            write_debug(
                Path(root), {"config_metadata": resolved, "layout_mode": "channels"}, graph=None,
                layout=False, routing=False, svg=False,
            )
            debug = json.loads(
                (Path(root) / "effective_config.json").read_text(encoding="utf-8")
            )
        self.assertEqual(debug["layout_mode"], "channels")
        self.assertIn("objective", debug["used"])

    def test_compact_topology_resolves_before_loading_rtl(self):
        from verilog2tc import tc_topology_compaction as compaction

        compact_main = compaction.main
        resolved = ConfigResolver.resolve(mode="channels")
        with tempfile.TemporaryDirectory() as root, \
                patch.object(
                    compaction.ConfigResolver, "resolve", return_value=resolved
                ) as resolve, \
                patch("verilog2tc.tc_topology_compaction.run_yosys_to_json",
                      side_effect=RuntimeError("stop after resolve")):
            with self.assertRaisesRegex(RuntimeError, "stop after resolve"):
                compact_main([
                    "test.v", "-t", "top", "-o", str(Path(root) / "out"),
                    "--local-geometry", "--effort", "thorough",
                ])
            self.assertEqual(resolve.call_args.kwargs["mode"], "channels")
            self.assertEqual(resolve.call_args.kwargs["cli_overrides"]["effort"], "thorough")


if __name__ == "__main__":
    unittest.main()
