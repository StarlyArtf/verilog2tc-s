import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from verilog2tc.cli import compile_verilog_to_tc, main
from verilog2tc.tc_binary import build_custom_component_header, parse_circuit_bytes, serialize_circuit_v16
from verilog2tc.tc_channels import route_channels
from verilog2tc.tc_geometry import GeometryError, check_geometry, footprint
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_place import layered_columns
from verilog2tc.tc_route import MazeRouter, build_tc_comps, route_and_emit
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.tc_validation import validate_layout


def wire(*points):
    return {"start": points[0], "end": points[-1], "points": list(points)}


class GeometryTests(unittest.TestCase):
    def test_clean_crossing_and_explicit_junction(self):
        cross = check_geometry([], [wire((-2, 0), (2, 0)), wire((0, -2), (0, 2))])
        self.assertEqual(cross.crossings, 1)
        self.assertEqual(len(cross.nets), 2)
        branch = check_geometry([], [
            wire((-2, 0), (0, 0)), wire((0, 0), (2, 0)), wire((0, 0), (0, 2)),
        ])
        self.assertEqual(len(branch.nets), 1)
        self.assertEqual(branch.crossings, 0)

    def test_rejects_unsplit_tee_diagonals_and_coordinate_overflow(self):
        for wires in (
            [wire((-2, 0), (2, 0)), wire((0, 0), (0, 2))],
            [wire((0, 0), (2, 2))],
            [wire((32767, 0), (32768, 0))],
            [wire((0, 0), (0, 0))],
        ):
            with self.subTest(wires=wires), self.assertRaises(GeometryError):
                check_geometry([], wires)

    def test_rotation_and_body_range(self):
        f = footprint("not_bit", (4, 8), 1)
        self.assertEqual(f.inputs, ((4, 7),))
        self.assertEqual(f.output, (4, 10))
        with self.assertRaises(GeometryError):
            footprint("not_bit", (32767, 0), 0)
        with self.assertRaises(GeometryError):
            footprint("not_bit", (0, 0), 4)

    def test_detects_legal_geometry_with_wrong_electrical_connection(self):
        g = TCNetlist("swap")
        a = g.cc_input(1, "a")
        b = g.cc_input(1, "b")
        g.cc_output(a, 1, "x")
        g.cc_output(b, 1, "y")
        comps = build_tc_comps(g, {a: (0, 0), b: (0, 8), 2: (16, 8), 3: (16, 0)})
        wrong = [wire((3, 0), (13, 0)), wire((3, 8), (13, 8))]
        check_geometry(comps, wrong)
        with self.assertRaisesRegex(AssertionError, "LVS"):
            validate_layout(g, {"components": comps, "wires": wrong})

    def test_detects_rotated_pin_connectivity(self):
        g = TCNetlist("rotated")
        a = g.cc_input(1, "a")
        n = g.not1(a)
        g.cc_output(n, 1, "out")
        comps = build_tc_comps(g, {a: (0, 0), n: (8, 8), 2: (16, 16)})
        comps[n]["rot"] = 1
        wires = [
            wire((3, 0), (8, 0), (8, 7)),
            wire((8, 10), (8, 16), (13, 16)),
        ]
        validate_layout(g, {"components": comps, "wires": wires})

    def test_mixed_width_electrical_short(self):
        g = TCNetlist("short")
        a = g.cc_input(1, "a")
        b = g.cc_input(8, "b")
        o = g.cc_output(a, 1, "out")
        comps = build_tc_comps(g, {a: (0, 0), b: (0, 8), o: (24, 0)})
        wires = [wire((3, 0), (8, 0)), wire((3, 8), (8, 8), (8, 0)), wire((8, 0), (21, 0))]
        with self.assertRaisesRegex(AssertionError, "LVS short"):
            validate_layout(g, {"components": comps, "wires": wires})


class TopologyTests(unittest.TestCase):
    def test_rejects_multidriver_yosys_net(self):
        def gate(bit):
            return {"type": "$not", "port_directions": {"A": "input", "Y": "output"},
                    "connections": {"A": [bit], "Y": [4]}}
        design = {"modules": {"bad": {"cells": {"left": gate(2), "right": gate(3)}}}}
        with self.assertRaisesRegex(ValueError, "multiple drivers.*4"):
            map_yosys_to_tc(design, "bad")

    def test_feedback_cut_and_aliases(self):
        g = TCNetlist("acc")
        data = g.cc_input(8, "data")
        en = g.cc_input(1, "en")
        q = g.register(8)
        next_q = g.add(q, data, 8)
        g.wire_register(q, en, next_q)
        g.cc_output(q, 8, "count")
        g.signal_bits[next_q] = (("next_count", 0, 0),)
        nets = analyze_nets(g)
        self.assertEqual(nets[en].role, "ENABLE")
        self.assertEqual(nets[next_q].role, "FEEDBACK")
        self.assertEqual(nets[next_q].names, ("next_count",))
        layers = layered_columns(g, nets, LayoutConfig().layout)
        self.assertEqual(layers[0], [data, en])
        self.assertEqual(layers[-1], [4])
        self.assertLess(next(i for i, c in enumerate(layers) if q in c),
                        next(i for i, c in enumerate(layers) if next_q in c))

    def test_report_true_scc_without_downstream_logic(self):
        g = TCNetlist("cycle")
        a = g.not1(1)
        b = g.not1(a)
        g.cc_output(b, 1, "downstream")
        with self.assertRaisesRegex(ValueError, r"SCCs: \[\['not_bit#0', 'not_bit#1'\]\]"):
            analyze_nets(g)

    def test_large_fanout_routes_on_one_net(self):
        g = TCNetlist("fanout")
        a = g.cc_input(8, "bus")
        for i in range(16):
            g.cc_output(a, 8, f"sink{i}")
        nets = analyze_nets(g)
        self.assertTrue(nets[a].high_fanout)
        self.assertEqual(nets[a].width, 8)
        blob, stats = route_and_emit(g, layout="channels", verbose=False)
        actual = parse_circuit_bytes(blob)
        self.assertEqual(len(validate_layout(g, actual).nets), 1)
        self.assertGreater(stats["layout_metrics"]["shared_wire_ratio"], 0.3)
        ys = [c["pos"][1] for c in actual["components"] if c["kind"] == "cc_output"]
        self.assertEqual(ys, sorted(ys))


class LayoutRegressionTests(unittest.TestCase):
    @staticmethod
    def graph_cases():
        g = TCNetlist("combinational")
        a, b, carry_in = [g.cc_input(1, label) for label in ("a", "b", "ci")]
        xor = g.xor1(a, b)
        both = g.and1(a, b)
        outputs = {
            "and": both, "not": g.not1(a), "half_sum": xor, "half_carry": both,
            "full_sum": g.xor1(xor, carry_in),
            "full_carry": g.or1(both, g.and1(xor, carry_in)), "direct": a,
        }
        for label, node in outputs.items():
            g.cc_output(node, 1, label)
        yield g

        g = TCNetlist("parallel")
        a, b = [g.cc_input(8, label) for label in ("a", "b")]
        op = g.cc_input(2, "op")
        low = g.add(g.slice(a, 0, 4), g.slice(b, 0, 4), 4)
        carry = g.const(0, 1)
        sums = []
        for i in range(8):
            x, y = g.slice(a, i, 1), g.slice(b, i, 1)
            select = g.xor1(x, y)
            sums.append(g.xor1(select, carry))
            carry = g.or1(g.and1(x, y), g.and1(select, carry))
        result = g.concat_many(sums)
        alu = g.mux(g.slice(op, 0, 1), result, g.xorw(a, b, 8), 8)
        g.cc_output(low, 4, "nibble")
        g.cc_output(alu, 8, "alu")
        for i in range(4):
            g.cc_output(g.eq(op, g.const(i, 2), 2), 1, f"decode{i}")
        yield g

        g = TCNetlist("sequential")
        en = g.cc_input(1, "en")
        data = g.cc_input(8, "data")
        shift = [g.register(8, en, data)]
        for _ in range(3):
            shift.append(g.register(8, en, shift[-1]))
        state = g.register(1)
        g.wire_register(state, en, g.not1(state))
        cnt = g.counter(8, g.const(0, 1), g.const(0, 8))
        acc = g.register(8)
        g.wire_register(acc, en, g.add(acc, shift[-1], 8))
        for i, node in enumerate([*shift, state, cnt, acc]):
            g.cc_output(node, g.out_width(node), f"q{i}")
        yield g

    def test_legacy_layout_name_is_rejected(self):
        g = next(self.graph_cases())
        with self.assertRaisesRegex(ValueError, "Unknown layout"):
            route_and_emit(g, layout="legacy", verbose=False)

    def test_representative_circuits_and_determinism(self):
        for g in self.graph_cases():
            for style in ("readable", "compact", "hierarchical"):
                with self.subTest(graph=g.name, style=style):
                    opts = LayoutConfig().override(style=style)
                    first, stats = route_and_emit(g, layout="channels", config=opts, verbose=False)
                    second, _ = route_and_emit(g, layout="channels", config=opts, verbose=False)
                    self.assertEqual(first, second)
                    self.assertEqual(stats["layout_metrics"]["unconnected_pins"], 0)
                    validate_layout(g, parse_circuit_bytes(first, legacy_fallback=False))

    def test_maze_detours_around_component(self):
        g = TCNetlist("obstacle")
        a = g.cc_input(1, "a")
        block = g.const(1, 2)
        out = g.cc_output(a, 1, "out")
        positions = {a: (0, 0), block: (10, 0), out: (22, 0)}
        router = MazeRouter(g, positions)
        ok, _ = router.route_all()
        self.assertTrue(ok)
        validate_layout(g, {"components": build_tc_comps(g, positions), "wires": router.export_wires()})
        budget = replace(LayoutConfig(), routing=replace(LayoutConfig().routing, search_budget=1))
        blocked = MazeRouter(g, positions, config=budget)
        self.assertEqual(blocked.route_all(ripup_rounds=0), (False, 1))
        self.assertEqual(blocked.failed_nets, (a,))

    def test_ripup_evicts_midpath_blocker_beyond_terminal_neighborhood(self):
        g = TCNetlist("midpath_blocker")
        blocker = g.cc_input(1, "blocker")
        blocker_out = g.cc_output(blocker, 1, "blocker_out")
        failed = g.cc_input(1, "failed")
        failed_out = g.cc_output(failed, 1, "failed_out")
        positions = {
            blocker: (8, -4),
            blocker_out: (18, 4),
            failed: (-3, 0),
            failed_out: (23, 0),
        }
        config = replace(
            LayoutConfig(),
            routing=replace(LayoutConfig().routing, search_budget=30),
        )
        router = MazeRouter(g, positions, config=config)
        router.seed_trial_wires([{
            "net_id": blocker,
            "start": (11, -4),
            "end": (15, 4),
            "points": [(11, -4), (11, 0), (15, 0), (15, 4)],
            "comment": "",
            "color": 4,
        }])

        ok, failed_count = router.route_all(ripup_rounds=2)

        self.assertTrue(ok)
        self.assertEqual(failed_count, 0)
        self.assertEqual(router.failed_nets, ())

    def test_v16_long_wire_near_coordinate_limit(self):
        g = TCNetlist("wide")
        a = g.cc_input(8, "data")
        b = g.cc_output(a, 8, "out")
        components = build_tc_comps(g, {a: (20000, 0), b: (32765, 0)})
        data = serialize_circuit_v16(build_custom_component_header(1), components,
                                      [wire((20003, 0), (32762, 0))])
        parsed = parse_circuit_bytes(data)
        self.assertGreater(len(parsed["wires"][0]["points"]), 2)
        validate_layout(g, parsed)

    def test_bit_bundle_order_and_channel_expansion(self):
        g = TCNetlist("bundle")
        for bit in range(4):
            node = g.cc_input(1, f"bit{bit}")
            g.signal_bits[node] = (("address", bit, 0),)
            g.cc_output(node, 1, f"out{bit}")
        config = LayoutConfig()
        nets = analyze_nets(g)
        trace = {}
        positions, wires = route_channels(g, config=config, net_info=nets, trace=trace)
        geometry = validate_layout(g, {"components": build_tc_comps(g, positions), "wires": wires})
        p2, w2 = route_channels(g, config=config, net_info=nets, feedback=1)
        expanded = validate_layout(g, {"components": build_tc_comps(g, p2), "wires": w2})
        assign = [trace["global_routes"][n] for _, n in trace["bus_groups"]["address"]]
        self.assertEqual(len({a["band"] for a in assign}), 1)
        self.assertEqual([a["track"] for a in assign], list(range(4)))
        self.assertGreater(expanded.bounds[1], geometry.bounds[1])

    def test_budget_and_failed_publication(self):
        g = next(self.graph_cases())
        with TemporaryDirectory() as path:
            output = Path(path) / "circuit.data"
            output.write_bytes(b"old")
            with patch("verilog2tc.cli.run_yosys_to_json", return_value=({}, g.name)), \
                 patch("verilog2tc.cli.map_yosys_to_tc", return_value=(g, set())), \
                 patch("verilog2tc.cli.verify_against_iverilog", side_effect=AssertionError("unmatched")):
                with self.assertRaisesRegex(AssertionError, "unmatched"):
                    compile_verilog_to_tc([], str(output), layout="channels", verify=True,
                                          layout_debug=True, verbose=False)
            self.assertEqual(output.read_bytes(), b"old")
            self.assertIn('"ok": false', (output.parent / "layout_debug" / "validation.json").read_text())
        with self.assertRaises(ValueError):
            replace(LayoutConfig(), routing=replace(LayoutConfig().routing, search_budget=0))

    def test_cli_rejects_invalid_cycles(self):
        self.assertEqual(main(["input.v", "-o", "unused", "--cycles", "0"]), 1)
