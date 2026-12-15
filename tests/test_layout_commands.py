import io
import unittest
from unittest.mock import patch
from contextlib import redirect_stderr, redirect_stdout
from verilog2tc.cli import main
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_config_resolver import ConfigResolver


class LayoutCommandTests(unittest.TestCase):
    def test_retired_entrypoints(self):
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit):
            main(["--help"])
        self.assertNotIn("pipeline", output.getvalue())
        for mode in ("semantic", "constructive", "auto"):
            with self.subTest(mode=mode):
                with self.assertRaises(ValueError):
                    ConfigResolver.resolve(mode=mode)
                with self.assertRaisesRegex(ValueError, "Unknown layout"):
                    route_and_emit(TCNetlist(), layout=mode)
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    main(["test.v", "-o", "out", "-l", mode])

    def test_pcl_and_channels_own_native_decoder_pads(self):
        for width in (1, 2, 3):
            g = TCNetlist("decoder")
            for i, output in enumerate(g.decoder(g.cc_input(width, "select"))):
                g.cc_output(output, 1, f"q{i}")
            for mode in ("pcl", "channels"):
                with self.subTest(width=width, mode=mode):
                    _, stats = route_and_emit(g, layout=mode, verbose=False)
                    self.assertEqual(stats["search"]["selected_engine"], "pcl")
                    self.assertFalse(stats["search"]["whole_circuit_fallback"])

    def test_default_selects_pcl_and_excludes_removed_modes(self):
        g = TCNetlist("inverter")
        g.cc_output(g.not1(g.cc_input(1, "a")), 1, "y")
        blob, stats = route_and_emit(g, verbose=False)
        engines = stats["search"]["engines"]
        self.assertEqual(engines, ("pcl",))
        self.assertEqual(blob, route_and_emit(g, layout="pcl", verbose=False)[0])
        self.assertFalse({"channels", "semantic", "constructive"}.intersection(engines))

    def test_channel_cli_alias_and_reserved_routes_use_pcl(self):
        from verilog2tc.tc_layout_config import HIERARCHY_MODES, LAYOUT_MODES
        self.assertNotIn("channels", LAYOUT_MODES)
        self.assertNotIn("channels", HIERARCHY_MODES)
        self.assertNotIn("auto", LAYOUT_MODES)
        self.assertNotIn("auto", HIERARCHY_MODES)
        with patch("verilog2tc.cli.compile_verilog_to_tc") as compile_board:
            self.assertEqual(main(["a.v", "-o", "out"]), 0)
            self.assertEqual(compile_board.call_args.kwargs["layout"], "pcl")
            self.assertEqual(main(["a.v", "-o", "out", "-l", "channels", "--reserve-tracks"]), 0)
            self.assertEqual(compile_board.call_args.kwargs["layout"], "pcl")
            self.assertTrue(compile_board.call_args.kwargs["reserve_tracks"])
        for layout in ("pcl", "channels"):
            g = TCNetlist("reserve")
            g.cc_output(g.not1(g.cc_input(1, "a")), 1, "y")
            debug = {}
            blob, stats = route_and_emit(g, layout=layout, reserve_tracks=True, verbose=False, debug=debug)
            self.assertTrue(blob)
            self.assertEqual(stats["search"]["engines"], ("pcl",))
            self.assertEqual(stats["search"]["pcl_strategy"], "reserved")
            self.assertIn("schematic", debug["trace"])

    def test_thorough_pcl_compares_column_strategy(self):
        g = TCNetlist("inverter")
        g.cc_output(g.not1(g.cc_input(1, "a")), 1, "y")
        config = ConfigResolver.resolve(mode="pcl", cli_overrides={"effort": "thorough"}).config
        debug = {}
        route_and_emit(g, layout="pcl", config=config, verbose=False, debug=debug)
        trial = next(t for t in debug["engine_trials"] if t["engine"] == "pcl")
        names = [c["name"] for c in trial["candidates"]]
        self.assertTrue(any(name.startswith("pcl-") for name in names))
        self.assertTrue(any(name.startswith(("balanced-", "layered-")) for name in names))

    def test_pcl_can_recover_with_columns_without_engine_switch(self):
        g = TCNetlist("recover")
        g.cc_output(g.not1(g.cc_input(1, "a")), 1, "y")
        with patch("verilog2tc.tc_pcl.plan_products", side_effect=ValueError("no trunk")):
            blob, stats = route_and_emit(g, layout="pcl", fallback="adaptive", verbose=False)
        self.assertTrue(blob)
        self.assertEqual(stats["search"]["pcl_strategy"], "columns")
        self.assertFalse(stats["search"]["whole_circuit_fallback"])
        self.assertTrue(any(item["error"] == "no trunk" for item in stats["search"]["rejections"]))
