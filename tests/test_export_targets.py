import json
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from verilog2tc.cli import main
from verilog2tc.tc_architecture import read_architecture, test_device as device
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_geometry import footprint
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import RoutingFailure, route_and_emit
from verilog2tc.tc_workshop import check_canvas


class ExportTargetTests(unittest.TestCase):
    def test_all_target_hierarchy_combinations(self):
        rtl = """
        module child(input [7:0] a, output [7:0] y);
        assign y = ~a;
        endmodule
        module top(input [7:0] data, input en, output [7:0] result, output zero);
        wire [7:0] x;
        child u(data, x);
        assign result = en ? x : data;
        assign zero = !x;
        endmodule
        """
        with TemporaryDirectory() as folder:
            src = Path(folder)/"demo.v"
            src.write_text(rtl)
            for target in ("foundry", "architecture"):
                for hierarchy in ("flat", "preserve"):
                    with self.subTest(target=target, hierarchy=hierarchy):
                        output = Path(folder)/(target+"-"+hierarchy)
                        args = [str(src), "-t", "top", "-o", str(output), "--target", target,
                                "--hierarchy", hierarchy, "--effort", "fast", "-v", "-n", "12", "-q"]
                        if hierarchy == "flat":
                            args.append("--debug")
                        plain = output.with_name(output.name + "-plain")
                        plain_args = [str(plain) if arg == str(output) else arg for arg in args]
                        self.assertEqual(main(plain_args), 0)
                        args.append("--wire-comments" if hierarchy == "preserve" else "--pin-comments")
                        self.assertEqual(main(args), 0)
                        for file in output.rglob("circuit.data"):
                            baseline = parse_circuit_bytes((plain/file.relative_to(output)).read_bytes())
                            labeled = parse_circuit_bytes(file.read_bytes())
                            self.assertTrue(all(not w["comment"] for w in baseline["wires"]))
                            for wire in labeled["wires"]:
                                self.assertTrue(wire["comment"])
                                wire["comment"] = ""
                            self.assertEqual(baseline, labeled)
                        if hierarchy == "preserve":
                            manifest = json.loads((output/"hierarchy.json").read_text())
                            self.assertEqual(manifest["top_layout"]["canvas"]["side"],
                                             2040 if target == "architecture" else 1024)
                            self.assertEqual(manifest["definitions"]["child"]["layout"]["canvas"]["side"], 1024)
                            path = output/manifest["top_file"]
                            self.assertIn(target, path.parts)
                        else:
                            path = output/"circuit.data"
                        board = parse_circuit_bytes(path.read_bytes(), legacy_fallback=False)
                        self.assertTrue(board["wires"])
                        self.assertTrue(all(w["comment"] for w in board["wires"]))
                        if hierarchy == "preserve":
                            self.assertIn("u.y (8 bit)", {w["comment"] for w in board["wires"]})
                        self.assertEqual(board["custom_id"] == 0, target == "architecture")
                        self.assertEqual(bool(board["dependencies"]), hierarchy == "preserve")
                        kinds = {c["kind"] for c in board["components"]}
                        if target == "architecture":
                            self.assertFalse({"cc_input", "cc_output"} & kinds)
                            self.assertTrue({"push_button", "constant", "probe_wire_bit", "probe_wire_word"} <= kinds)
                        else:
                            self.assertTrue({"cc_input", "cc_output"} <= kinds)
                        if hierarchy == "flat":
                            check_canvas(board["components"], board["wires"], target=target)
                            layout = json.loads((output/"layout_debug"/"layout.json").read_text())
                            self.assertEqual(layout["target"], target)
                            self.assertEqual([c["kind"] for c in layout["components"]],
                                             [c["kind"] for c in board["components"]])

    def test_architecture_exact_fit_and_overflow(self):
        graph = TCNetlist("line")
        a = graph.cc_input(1, "a")
        b = graph.cc_output(a, 1, "b")

        def run(distance, target):
            points = [(3, 0), (distance-3, 0)]
            wire = dict(start=points[0], end=points[1], points=points, color=4, comment="")
            with patch("verilog2tc.tc_route.route_maze",
                       return_value=({a: (0, 0), b: (distance, 0)}, [wire])):
                return route_and_emit(graph, layout="maze", target=target, verbose=False)

        with self.assertRaisesRegex(RoutingFailure, "Workshop 1024x1024"):
            run(2039, "foundry")
        blob, stats = run(2039, "architecture")
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        self.assertEqual(stats["canvas"]["bounds"][::2], (-1020, 1019))
        self.assertEqual(read_architecture(graph, board)[0].nodes, graph.nodes)
        board["components"][0]["word_size"] = 8
        with self.assertRaisesRegex(AssertionError, "device mismatch"):
            read_architecture(graph, board)
        with self.assertRaisesRegex(RoutingFailure, "Architecture 2040x2040: occupied 2041x3, overflow x=1"):
            run(2040, "architecture")

    def test_rotated_controls_keep_actual_wire_pads(self):
        for kind in ("cc_input", "cc_output"):
            for bits in (1, 32):
                for rot in range(4):
                    part = dict(kind=kind, word_size=bits, rot=rot, pos=(-19, 33))
                    old = footprint(kind, part["pos"], rot)
                    new = device(part, keep_pin=True)
                    shape = footprint(new["kind"], new["pos"], rot)
                    self.assertEqual((old.inputs, old.outputs), (shape.inputs, shape.outputs))
                    self.assertLessEqual(shape.body, old.body)

    def test_legacy_export_flags_are_rejected_before_compilation(self):
        for flags in (["--architecture"], ["--foundry"], ["--hierarchy-top", "architecture"],
                      ["-H", "pkg"], ["--export-hierarchy", "pkg"]):
            with self.subTest(flags=flags), redirect_stderr(StringIO()) as errors:
                with self.assertRaises(SystemExit) as failure:
                    main(["input.v", "-o", "out", *flags])
                self.assertEqual(failure.exception.code, 2)
                self.assertIn("unrecognized arguments: " + flags[0], errors.getvalue())
