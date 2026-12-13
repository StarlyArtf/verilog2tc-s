import io
import unittest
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
        for mode in ("semantic", "constructive"):
            with self.subTest(mode=mode):
                with self.assertRaises(ValueError):
                    ConfigResolver.resolve(mode=mode)
                with self.assertRaisesRegex(ValueError, "Unknown layout"):
                    route_and_emit(TCNetlist(), layout=mode)
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    main(["test.v", "-o", "out", "-l", mode])

    def test_auto_and_channels_own_native_decoder_pads(self):
        for width in (1, 2, 3):
            g = TCNetlist("decoder")
            for i, output in enumerate(g.decoder(g.cc_input(width, "select"))):
                g.cc_output(output, 1, f"q{i}")
            for mode in ("auto", "channels"):
                with self.subTest(width=width, mode=mode):
                    _, stats = route_and_emit(g, layout=mode, verbose=False)
                    self.assertEqual(stats["layout"], "channels-reserved")
                    self.assertFalse(stats["search"]["whole_circuit_fallback"])

    def test_auto_includes_pcl_and_excludes_removed_modes(self):
        g = TCNetlist("inverter")
        g.cc_output(g.not1(g.cc_input(1, "a")), 1, "y")
        _, stats = route_and_emit(g, verbose=False)
        engines = stats["search"]["engines"]
        self.assertIn("pcl", engines)
        self.assertFalse({"semantic", "constructive"}.intersection(engines))
