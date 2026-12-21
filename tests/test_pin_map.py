import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_pin_map import check_pin_access, load_pins, pin_map, pin_plan, validate_pins
from verilog2tc.tc_route import route_and_emit


class PinMapTests(unittest.TestCase):
    def graph(self, reverse=False):
        g = TCNetlist("locked")
        a, b = [g.cc_input(1, name) for name in ("ba" if reverse else "ab")]
        g.cc_output(g.or1(a, b) if reverse else g.and1(a, b), 1, "y")
        return g

    def test_reorder_and_change_logic(self):
        pins = pin_map(route_and_emit(self.graph(), layout="pcl", verbose=False)[0])
        board, _ = route_and_emit(self.graph(True), layout="channels",
                                  locked_pins=pins, verbose=False)
        self.assertEqual(pin_map(board), pins)

    def test_engine_21344_slots(self):
        from verilog2tc.tc_geometry import external_offset, slot_anchor, external_slot, boundary_slot
        # Overture child pins and both edges of the signed division transition.
        for pos, expected in [((-67, 3), (-8, 1)), ((66, -5), (9, 0)),
                              ((-37, -10), (-4, -1)), ((-23, 7), (-2, 1)),
                              ((-135, -134), (-16, -15)), ((-120, -119), (-15, -14))]:
            self.assertEqual(external_offset(pos), expected)
        for v in range(-512, 512):
            self.assertEqual(external_slot(v), int((v + 127) / 8) - 15)
            for sign in (-1, 1):
                s = boundary_slot(v, sign)
                self.assertGreaterEqual(sign * (slot_anchor(s) - v), 0)
                self.assertLess(sign * (slot_anchor(s - sign) - v), 0)
        for slot in range(-63, 65):
            for step in range(-3, 4):
                self.assertEqual(external_slot(slot_anchor(slot) + step), slot)

    def test_manual_slots(self):
        g = self.graph()
        pins = pin_map(route_and_emit(g, layout="pcl", verbose=False)[0])
        for name, slot in zip("aby", [[-4,-2], [-4,2], [4,0]]):
            pins[name]["slot"] = slot
        board, _ = route_and_emit(g, layout="pcl", locked_pins=pins, verbose=False)
        self.assertEqual(pin_map(board), pins)

    def test_pcl_reuses_trunk_after_pin_relocation(self):
        g = TCNetlist("fanout")
        src = g.cc_input(1, "d")
        for i in range(6):
            g.cc_output(src, 1, f"q{i}")
        pins = {"d": dict(direction="input", bits=1, slot=[-8, 0])}
        for i in range(6):
            pins[f"q{i}"] = dict(direction="output", bits=1, slot=[8, i-3])
        debug = {}
        blob, _ = route_and_emit(g, layout="pcl", locked_pins=pins, debug=debug, verbose=False)
        self.assertEqual(pin_map(blob), pins)
        trace = debug["trace"]["pcl"]
        self.assertIn(src, trace["pin_lock"]["reserved"])
        self.assertIn(src, trace["routed_trunks"])
        kind, vertical, coordinate, start, end = trace["trunk_guides"][src]
        self.assertEqual(kind, "PCL Fanout")
        self.assertTrue(any(
            a[0 if vertical else 1] == b[0 if vertical else 1] == coordinate
            for wire in debug["board"]["wires"]
            for a, b in zip(wire["points"], wire["points"][1:])))

    def test_distant_pins_block_all_four_rays(self):
        pins = {name: dict(direction="input", bits=1, slot=slot)
                for name, slot in zip("abcde", [[0,0], [-6,0], [7,0], [0,-5], [0,4]])}
        with self.assertRaisesRegex(ValueError, "Pin 'a'.*blocked on all four sides"):
            validate_pins(pins)
        del pins["e"]
        validate_pins(pins)

    def test_full_footprint_blocks_last_ray(self):
        parts = [dict(kind="cc_input", user_label="data", pos=(0,0), rot=0)]
        parts.extend(dict(kind="on", pos=p, rot=0) for p in [(-32,0), (32,0), (0,-32)])
        self.assertEqual(check_pin_access(parts)["data"], ["down"])
        # The RAM anchor is in a different column, but its body crosses the ray.
        parts.append(dict(kind="ram", pos=(8,32), rot=0))
        with self.assertRaisesRegex(ValueError, "data.*blocked"):
            check_pin_access(parts)

    def test_locked_port_with_only_one_open_ray(self):
        g = TCNetlist("one_side")
        src = g.cc_input(1, "data")
        for name in "abc":
            g.cc_output(src, 1, name)
        pins = {"data": dict(direction="input", bits=1, slot=[0,0])}
        for name, slot in zip("abc", [[-4,0], [4,0], [0,-4]]):
            pins[name] = dict(direction="output", bits=1, slot=slot)
        blob, stats = route_and_emit(g, layout="pcl", locked_pins=pins, verbose=False)
        self.assertEqual(pin_map(blob), pins)
        self.assertEqual(stats["canvas"]["pin_access"]["data"], ["down"])

    def test_default_expands_whole_column_around_fixed_obstacle(self):
        graph = TCNetlist("elastic")
        src = graph.cc_input(1, "data")
        enable = graph.cc_input(1, "en")
        pins = {"data": dict(direction="input", bits=1, slot=[0, 0]),
                "en": dict(direction="input", bits=1, slot=[0, 5], mode="horizontal")}
        for name, slot in zip("abcd", [[-1, 0], [3, 0], [0, -3], [0, 3]]):
            graph.cc_output(src if name != "d" else enable, 1, name)
            pins[name] = dict(direction="output", bits=1, mode="fixed", slot=slot)
        blob, stats = route_and_emit(graph, layout="pcl", locked_pins=pins, verbose=False)
        actual = pin_map(blob)
        self.assertEqual(stats["canvas"]["pin_expansion"], {"left": 2, "right": 0})
        self.assertEqual(stats["canvas"]["pin_movement"], dict(count=2, maximum=2, total=4))
        self.assertEqual(actual["data"]["slot"], [-2, 0])
        self.assertEqual(actual["en"]["slot"], [-2, 5])
        self.assertEqual(pins["data"]["slot"], [0, 0])
        for name in "abcd":
            self.assertEqual(actual[name]["slot"], pins[name]["slot"])
        pins["data"]["mode"] = "fixed"
        with self.assertRaisesRegex(ValueError, "blocked on all four sides"):
            route_and_emit(graph, layout="pcl", locked_pins=pins, verbose=False)

    def test_elastic_output_only_moves_right(self):
        g = TCNetlist("outward")
        pins = {"y": dict(direction="output", bits=1, slot=[0, 0])}
        for name, slot in zip("abcd", [[1, 0], [-3, 0], [0, -3], [0, 3]]):
            src = g.cc_input(1, name)
            pins[name] = dict(direction="input", bits=1, mode="fixed", slot=slot)
        g.cc_output(src, 1, "y")
        blob, stats = route_and_emit(g, layout="pcl", locked_pins=pins, verbose=False)
        self.assertEqual(pin_map(blob)["y"]["slot"], [2, 0])
        self.assertEqual(stats["canvas"]["pin_expansion"], {"left": 0, "right": 2})

    def test_preplanned_rows_all_backends(self):
        pins = {name: dict(direction="input" if name != "y" else "output", bits=1, slot=slot)
                for name, slot in zip("aby", [[-1, 2], [-1, -1], [1, 1]])}
        for mode in ("pcl", "maze", "channels", "topology", "pcl-ex"):
            with self.subTest(mode=mode):
                config = ConfigResolver.resolve(mode=mode, cli_overrides={"effort": "fast"}).config
                debug = {}
                blob, stats = route_and_emit(self.graph(), layout=mode, locked_pins=pins,
                                             config=config, fallback="strict", verbose=False, debug=debug)
                self.assertEqual(stats["canvas"]["pin_planning"], "before_routing")
                self.assertIsNone(pin_plan())
                actual = pin_map(blob)
                for name, spec in actual.items():
                    x, y = spec["slot"]
                    self.assertEqual(y, pins[name]["slot"][1])
                    self.assertTrue(x >= 1 if name == "y" else x <= -1)
                self.assertEqual(actual["a"]["slot"][0], actual["b"]["slot"][0])
                self.assertIn("pin_frame", debug["trace"])

    def test_rows_reach_v0_and_no_post_export_routing(self):
        from verilog2tc import tc_pcl, tc_route
        g = self.graph()
        pins = {n: dict(direction="output" if n == "y" else "input", bits=1, slot=slot,
                        mode="fixed") for n, slot in zip("aby", [[-6, 3], [-6, -2], [7, 1]])}
        original = tc_pcl._select_transports
        original_route = tc_route.MazeRouter.route_all
        calls = []

        def v0(plan, y, *args, **kwargs):
            self.assertEqual((y[0], y[1], y[3]), (24, -16, 8))
            calls.append("V0")
            return original(plan, y, *args, **kwargs)

        def route(router, *args, **kwargs):
            pin_plan(g).frame(router.positions)
            calls.append("route")
            return original_route(router, *args, **kwargs)

        config = ConfigResolver.resolve(mode="pcl", cli_overrides={"effort": "fast"}).config
        with patch.object(tc_pcl, "_select_transports", v0), patch.object(tc_route.MazeRouter, "route_all", route):
            blob, _ = route_and_emit(g, layout="pcl", config=config, locked_pins=pins, verbose=False)
        self.assertEqual(calls, ["V0", "route"])
        for name, spec in pin_map(blob).items():
            self.assertEqual(spec["slot"], pins[name]["slot"])

    def test_off_center_interface_stays_put(self):
        pins = {name: dict(direction="output" if name == "y" else "input", bits=1, slot=slot)
                for name, slot in zip("aby", [[-10, -1], [-10, 1], [-3, 0]])}
        for layout in ("pcl", "pcl-ex", "channels", "topology", "maze"):
            with self.subTest(layout=layout):
                blob, stats = route_and_emit(self.graph(), layout=layout, fallback="strict",
                                             locked_pins=pins, verbose=False)
                self.assertEqual(pin_map(blob), pins)
                self.assertNotIn("pin_expansion", stats["canvas"])
                self.assertEqual(stats["canvas"]["pin_movement"]["count"], 0)

    def test_pcl_preserves_tight_interface(self):
        g = TCNetlist("chain")
        a, b = [g.cc_input(1, n) for n in "ab"]
        for _ in range(6):
            a = g.and1(a, b)
        g.cc_output(a, 1, "y")
        pins = {name: dict(direction="output" if name == "y" else "input", bits=1, slot=slot)
                for name, slot in zip("aby", [[-1, -1], [-1, 1], [1, 0]])}
        blob, stats = route_and_emit(g, layout="pcl", locked_pins=pins, verbose=False)
        self.assertEqual(pin_map(blob), pins)
        self.assertEqual(stats["canvas"]["pin_movement"]["count"], 0)

    def test_partial_keeps_existing_ports_and_places_new_ones(self):
        pins = {"a": dict(direction="input", bits=1, slot=[-5, 1], mode="fixed")}
        for layout in ("pcl", "pcl-ex", "channels", "topology", "maze"):
            with self.subTest(layout=layout):
                blob, stats = route_and_emit(self.graph(), layout=layout, fallback="strict",
                                             locked_pins=pins, pin_policy="partial", verbose=False)
                actual = pin_map(blob)
                validate_pins(actual, self.graph())
                self.assertEqual(actual["a"]["slot"], [-5, 1])
                self.assertEqual(stats["canvas"]["pin_movement"]["count"], 0)
                self.assertEqual(set(stats["canvas"]["auto_pins"]), {"b", "y"})
        self.assertEqual(set(pins), {"a"})

    def test_partial_still_checks_supplied_ports(self):
        spec = dict(direction="input", bits=1, slot=[-3, 0])
        for pins in ({"unknown": spec}, {"y": spec}, {"a": dict(spec, bits=8)}):
            with self.assertRaises(ValueError):
                validate_pins(pins, self.graph(), policy="partial")

    def test_mode_override_and_partial_export_roundtrip(self):
        from verilog2tc.cli import main
        old = TCNetlist("old")
        old.cc_output(old.cc_input(1, "a"), 1, "y")
        blob, _ = route_and_emit(old, layout="pcl", verbose=False)
        graph = self.graph()
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "old.data"
            source.write_bytes(blob)
            output = Path(tmp) / "new.json"
            with self.assertRaisesRegex(ValueError, "missing"):
                load_pins(source, graph)
            args = ["new.v", "-o", str(Path(tmp) / "new"), "-l", "pcl", "--quiet",
                    "--pins", str(source), "--pin-mode", "fixed", "--pin-policy", "partial",
                    "--export-pins", str(output)]
            with patch("verilog2tc.cli.run_yosys_to_json", return_value=({}, "new")), \
                    patch("verilog2tc.cli.map_yosys_to_tc", return_value=(graph, set())):
                self.assertEqual(main(args), 0)
            data = json.loads(output.read_text())
            for name, spec in pin_map(blob).items():
                self.assertEqual(data[name], dict(spec, mode="fixed"))
            self.assertNotIn("mode", data["b"])
            self.assertEqual(load_pins(output, graph), data)
            self.assertTrue(all(s["mode"] == "horizontal"
                                for s in load_pins(output, graph, mode="horizontal").values()))
            self.assertEqual(source.read_bytes(), blob)

    def test_empty_partial_uses_unconstrained_layout(self):
        blob, stats = route_and_emit(self.graph(), layout="pcl", locked_pins={},
                                     pin_policy="partial", verbose=False)
        self.assertEqual(set(pin_map(blob)), set("aby"))
        self.assertNotIn("pin_expansion", stats["canvas"])

    def test_selection_prefers_less_pin_movement(self):
        from verilog2tc.tc_route import Candidate, _select_candidates
        def candidate(area, count, maximum, total):
            return Candidate("test", {}, {}, dict(area=area, wire_length=area,
                             pin_movement=dict(count=count, maximum=maximum, total=total)), {}, area)
        ordered = [candidate(5, 0, 0, 0), candidate(4, 1, 3, 3), candidate(3, 2, 2, 3),
                   candidate(2, 2, 2, 4), candidate(1, 2, 3, 4)]
        for layout in ("pcl", "pcl-ex", "channels", "topology"):
            self.assertEqual(_select_candidates(ordered[::-1], layout), ordered)

    def test_invalid_interface(self):
        g = self.graph()
        pins = pin_map(route_and_emit(g, layout="pcl", verbose=False)[0])
        for wrong in ({}, dict(pins, a=pins["b"]),
                      dict(pins, a=dict(pins["a"], mode="vertical")),
                      dict(pins, a=dict(pins["a"], bits=8)),
                      dict(pins, a=dict(pins["a"], slot=[100,0]))):
            with self.assertRaises(ValueError):
                route_and_emit(g, locked_pins=wrong, verbose=False)
