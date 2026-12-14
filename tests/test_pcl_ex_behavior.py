"""PCL-ex packing, compaction and external pin guarantees."""
from pathlib import Path
import unittest
from unittest.mock import patch

from tools.benchmark_topology_builtins import chain, mux8, register_bank, ripple
from verilog2tc.tc_architecture import read_architecture
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_pcl_ex import check_boundary
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import MazeRouter, RoutingFailure, route_and_emit
from verilog2tc.tc_validation import validate_layout


def inverter():
    g = TCNetlist()
    g.cc_output(g.not1(g.cc_input(1, "a")), 1, "z")
    return g


class PclExBehaviorTests(unittest.TestCase):
    def emit(self, g, target="foundry"):
        blob, stats = route_and_emit(g, layout="pcl-ex", target=target, verbose=False)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        self.assertEqual(stats["layout_metrics"]["diagonal_steps"], 0)
        for wire in board["wires"]:
            self.assertTrue(all(
                a[0] == b[0] or a[1] == b[1]
                for a, b in zip(wire["points"], wire["points"][1:])
            ))
        search = stats["search"]
        self.assertEqual(search["selected_engine"], "pcl-ex")
        self.assertFalse(search["whole_circuit_fallback"])
        trials = search["packing"]
        self.assertTrue(trials[-1]["routed"])
        self.assertTrue(all(not t["routed"] and t["failed"] for t in trials[:-1]))
        if target == "architecture":
            read_architecture(g, board, ignore_bodies=True)
        else:
            geometry = validate_layout(g, board, ignore_bodies=True)
            check_boundary(board["components"], geometry.footprints, board["wires"])
        return board, stats

    def test_contact_and_stop_at_first_success(self):
        board, stats = self.emit(inverter())
        self.assertEqual(len(stats["search"]["packing"]), 1)
        self.assertEqual(stats["search"]["packing"][0]["pin_pitch"], (1, 1))
        self.assertTrue(all(len(w["points"]) == 2 for w in board["wires"]))
        self.assertEqual(stats["width"], 16)
        self.assertEqual(stats["height"], 5)

    def test_fixed_anchors_retried_before_spacing(self):
        original = MazeRouter.route_all
        seen = []

        def interrupt(router, *args, **kwargs):
            seen.append(dict(router.positions))
            if len(seen) == 1:
                router.failed_nets = (0, 1)
                return False, 2
            return original(router, *args, **kwargs)

        with patch.object(MazeRouter, "route_all", interrupt):
            self.emit(inverter())
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])

    def test_compaction_and_required_structures(self):
        for make in (chain, mux8, register_bank, ripple):
            with self.subTest(graph=make.__name__):
                g = make()
                _, stats = self.emit(g)
                self.assertEqual(stats["layout_metrics"]["mandatory_invariant_failures"], 0)
                if make in (chain, mux8):
                    _, maze = route_and_emit(g, layout="maze", verbose=False)
                    self.assertLess(stats["area"], maze["area"])

    def test_bus_order_and_peripheral_wires(self):
        g = TCNetlist()
        for bit in (2, 0, 1):
            g.cc_output(g.not1(g.cc_input(1, f"x[{bit}]")), 1, f"z[{bit}]")
        for target in ("foundry", "architecture"):
            board, _ = self.emit(g, target)
            parts = board["components"]
            for prefix in ("x", "z"):
                ys = [next(c["pos"][1] for c in parts if c["user_label"] == f"{prefix}[{i}]")
                      for i in range(3)]
                self.assertEqual(ys, sorted(ys))
            left, right = parts[0]["pos"][0], parts[2]["pos"][0]
            self.assertTrue(all(left < c["pos"][0] < right for c in parts[1::3]))
            self.assertTrue(all(left < x < right for w in board["wires"] for x, _ in w["points"]))

    def test_direct_bus_and_native_decoder(self):
        g = TCNetlist()
        g.cc_output(g.cc_input(8, "x"), 8, "y")
        self.emit(g)
        self.emit(g, "architecture")
        g = TCNetlist()
        for i, src in enumerate(g.decoder(g.cc_input(2, "x"))):
            g.cc_output(src, 1, f"y{i}")
        self.emit(g)

    def test_alu_consumer_pitch_before_wide_channels(self):
        from verilog2tc.tech_map import map_yosys_to_tc
        from verilog2tc.yosys_frontend import run_yosys_to_json
        source = str(Path(__file__).with_name("test_alu.v"))
        g, _ = map_yosys_to_tc(*run_yosys_to_json([source], "full_alu"))
        _, stats = self.emit(g)
        trials = stats["search"]["packing"]
        self.assertEqual(trials[0]["order"], "consumer")
        self.assertEqual([t["pin_pitch"] for t in trials[:4]],
                         [(1, 1), (2, 2), (3, 2), (4, 3)])
        first_column = next(i for i, t in enumerate(trials) if "gap" in t)
        self.assertEqual(trials[first_column]["gap"], (2, 1))
        self.assertFalse(any(
            max(t.get("gap", t.get("pin_pitch"))) >= 5 for t in trials[:first_column]
        ))
        _, maze = route_and_emit(g, layout="maze", verbose=False)
        self.assertLess(stats["area"], maze["area"])

    def test_compaction_chooses_smallest_verified_axis_order(self):
        _, stats = self.emit(ripple())
        search = stats["search"]
        cuts = search["packing"][-1]["compaction"]
        self.assertEqual({t["order"] for t in cuts}, {"xy", "yx"})
        self.assertLess(stats["area"], cuts[0]["before"])
        self.assertEqual(stats["area"], min(t["after"] for t in cuts))
        self.assertIn(search["compaction_order"], {
            t["order"] for t in cuts if t["after"] == stats["area"]})

    def test_illegal_compression_retains_valid_original(self):
        def collision(graph, recognition, pos, wires, axes, *, ignore_bodies=False):
            return dict.fromkeys(pos, (0, 0)), wires

        with patch("verilog2tc.tc_pcl_ex_compaction.compact", collision):
            _, stats = self.emit(chain())
        search = stats["search"]
        self.assertIsNone(search["compaction_order"])
        cuts = search["packing"][-1]["compaction"]
        self.assertTrue(all("error" in t for t in cuts))
        self.assertEqual(stats["area"], cuts[0]["before"])

    def test_no_backend_switch_or_export_on_port_overflow(self):
        g = TCNetlist()
        src = g.cc_input(1, "a")
        for i in range(129):
            g.cc_output(src, 1, f"z{i}")
        with patch.object(MazeRouter, "route_all") as route:
            with self.assertRaisesRegex(RoutingFailure, "overflow"):
                route_and_emit(g, layout="pcl-ex", fallback="adaptive", verbose=False)
            route.assert_not_called()
