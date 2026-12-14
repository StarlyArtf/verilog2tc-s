from pathlib import Path
from types import SimpleNamespace
import unittest

from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_pcl import (
    Product, ram_clearance, _choose_transport, _cross_penalty, _normalize_segments,
    _geometry_pair_count, _v1_refine_order, configure_trees, _pair_intersections, _segments_cross, _spacing, plan_products,
)
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tc_validation import validate_layout
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


class PclTests(unittest.TestCase):
    def layout(self, graph):
        debug = {}
        blob, stats = route_and_emit(graph, layout="pcl", verbose=False, debug=debug)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        validate_layout(graph, board)
        self.assertTrue(stats["layout"].startswith("pcl-"))
        trace = debug["trace"]["pcl"]
        prediction = trace["transport_prediction"]
        self.assertLessEqual(
            prediction["global_cost"], prediction["initial_global_cost"],
        )
        self.assertTrue(all(round_["delta"] <= 1e-9 for round_ in prediction["rounds"]))
        v1 = prediction.get("v1", {})
        self.assertIn("v1", prediction)
        if "initial_cost" in v1:
            self.assertLessEqual(v1["global_cost"], v1["initial_cost"])
            self.assertAlmostEqual(v1["rounds"][-1]["cost"], v1["global_cost"], places=5)
            prior = v1["initial_cost"]
            for round_ in v1["rounds"]:
                self.assertLessEqual(round_["cost"], prior)
                prior = round_["cost"]
        diagnostics = prediction["routing_diagnostics"]
        self.assertIn("astar_expansions", diagnostics)
        self.assertIn("max_net_astar_expansions", diagnostics)
        self.assertIn("ripup_attempts", diagnostics)
        self.assertIn("trunk_access_failures", diagnostics)
        self.assertIn("pin_escape_failures", diagnostics)
        self.assertLessEqual(len(diagnostics["top10_astar_nets"]), 10)
        return board, trace

    def test_dependent_reads_of_one_ram(self):
        # Instruction fetch feeds the address of a different load port.
        g = TCNetlist("unified")
        en = g.const(1, 1)
        pc = g.cc_input(32, "pc")
        ram = g._add("sram_bank", 32, [], [65536, 2, 0])
        fetch = g._add("sram_read", 32, [en, pc], [1])
        data = g._add("sram_read", 32, [], [2])
        addr = g.add(fetch, g.const(4, 32), 32)
        g.nodes[data]["inputs"] = [en, addr]
        g.cc_output(data, 32, "value")
        g.topo_order()
        plan = plan_products(g, analyze_nets(g))
        self.assertLess(plan.rank[ram], plan.rank[addr])
        product = next(p for p in plan.products if p.source == addr)
        self.assertTrue(any(dst == ram and back for dst, _, back in product.taps))
        g.nodes[addr]["inputs"][0] = data
        with self.assertRaisesRegex(ValueError, "Combinational loop"):
            plan_products(g, analyze_nets(g))

    def test_intermediate_trunk(self):
        g = TCNetlist("shared")
        a, b = (g.cc_input(1, name) for name in ("a", "b"))
        shared = g.and1(a, b)
        for name, value in (("x", g.or1(shared, a)), ("y", g.xor1(shared, b)),
                            ("z", g.not1(shared))):
            g.cc_output(value, 1, name)
        board, trace = self.layout(g)
        self.assertIn(shared, trace["routed_trunks"])
        self.assertEqual(board, self.layout(g)[0])

    def choose_transport(self, driver, taps, ranks, ys, gap=4):
        product = Product(0, driver, 0, tuple(taps))
        plan = SimpleNamespace(rank=ranks, demand={})
        return _choose_transport(product, plan, ys, gap)

    def test_transport_structures_are_cost_selected(self):
        direct = self.choose_transport(
            1, [(2, 0, False)], {1: 0, 2: 1}, {1: 0, 2: 4},
        )
        self.assertEqual(direct.kind, "direct")

        local = self.choose_transport(
            1,
            [(2, 0, False), (3, 1, False), (4, -1, False)],
            {1: 0, 2: 1, 3: 1, 4: 1},
            {1: 0, 2: 0, 3: 2, 4: 4},
        )
        self.assertEqual(local.kind, "local_trunk")

        global_trunk = self.choose_transport(
            1,
            [(2, 0, False), (3, 1, False), (4, -1, False), (5, 0, False)],
            {1: 0, 2: 1, 3: 1, 4: 1, 5: 1},
            {1: 0, 2: 0, 3: 10, 4: 20, 5: 30},
        )
        self.assertEqual(global_trunk.kind, "global_trunk")

        taps = tuple((node, 0, False) for node in range(2, 12))
        ranks = {1: 0, **{node: 1 if node < 7 else 10 for node in range(2, 12)}}
        ys = {1: 10}
        ys.update({node: 0 if node < 7 else 24 for node in range(2, 12)})
        tree = self.choose_transport(1, taps, ranks, ys)
        self.assertEqual(tree.kind, "hierarchical_tree")

        feedback = self.choose_transport(
            10,
            [(11, 0, False), (2, 0, True), (3, 1, True)],
            {10: 10, 11: 11, 2: 1, 3: 1},
            {10: 0, 11: 3, 2: 2, 3: 4},
        )
        self.assertEqual(feedback.kind, "feedback_loop")
        for result in (direct, local, global_trunk, tree, feedback):
            self.assertEqual(
                [kind for kind, _ in result.candidates],
                ["direct", "local_trunk", "global_trunk",
                 "hierarchical_tree", "feedback_loop"],
            )

    def test_v1_all_segment_pairs_and_duplicate_corners(self):
        left = ((0, 0, 10, 0), (0, 4, 10, 4), (0, 0, 0, 4))
        right = ((0, 0, 3, 0), (0, 0, 0, 4), (5, 0, 5, 4))
        self.assertEqual(_geometry_pair_count(left, right), 4)
        self.assertEqual(_geometry_pair_count(right, left), 4)

    def test_v1_moving_body_changes_unrelated_net(self):
        graph = TCNetlist("obstacle")
        fixed = graph.cc_input(1, "fixed")
        left, right = graph.const(1, 1), graph.const(0, 1)
        for src, name in ((fixed, "pass"), (left, "hi"), (right, "lo")):
            graph.cc_output(src, 1, name)
        nets = analyze_nets(graph)
        plan = plan_products(graph, nets)
        # Only the two constants may exchange rows. The unchanged pass-through
        # crosses the left constant before, but neither constant after, the swap.
        plan.rank = {0: 0, left: 1, right: 1, 3: 2, 4: 3, 5: 4}
        positions = dict(enumerate([(0, 0), (12, 0), (25, 12), (20, 0), (40, 12), (40, 0)]))
        choices = {n: SimpleNamespace(kind="direct") for n in nets}
        _, _, v1 = _v1_refine_order(
            graph, nets, plan, choices, {n: y for n, (_, y) in positions.items()},
            positions, dict.fromkeys(positions, 0), {}, 4, (), 1)
        self.assertEqual(v1["modifications"], 1)
        self.assertEqual(v1["rounds"][-1]["cost"], v1["global_cost"])
        self.assertEqual(v1["obstacles"], 0)

    def test_physical_tree_and_rollback(self):
        from verilog2tc.tc_route import MazeRouter, build_tc_comps
        from unittest.mock import patch
        graph = TCNetlist("tree")
        src = graph.cc_input(1, "src")
        positions = {src: (0, 0)}
        for i, y in enumerate((-28, -20, 20, 28)):
            graph.cc_output(src, 1, f"q{i}")
            positions[i+1] = (36, y)
        for fail in (False, True):
            router = MazeRouter(graph, positions, nets=analyze_nets(graph))
            configure_trees(router, [src], 4)
            self.assertEqual(len(router.cluster_plans[src]), 2)
            original = router._route_pair
            calls = []
            def attempt(net, sources, target):
                calls.append((set(sources), target))
                if fail and len(calls) == 2:
                    return None
                return original(net, sources, target)
            with patch.object(router, "_route_pair", side_effect=attempt):
                self.assertTrue(router.route_all()[0])
            self.assertIn(calls[0][1], calls[1][0])
            self.assertNotIn(router.footprints[src].output, calls[1][0])
            self.assertEqual(router.routed_clusters, {} if fail else {src: 2})
            validate_layout(graph, {"components": build_tc_comps(graph, positions),
                                    "wires": router.export_wires()})

    def test_rotated_physical_clusters(self):
        from verilog2tc.tc_pcl import record_routes
        from verilog2tc.tc_route import MazeRouter, build_tc_comps
        graph = TCNetlist("rotated_tree")
        src = graph.cc_input(1, "src")
        positions = {src: (0, 0)}
        for i, x in enumerate((-28, -20, 20, 28)):
            graph.cc_output(src, 1, f"q{i}")
            positions[i+1] = (x, 36)
        rotations = dict.fromkeys(positions, 1)
        router = MazeRouter(graph, positions, nets=analyze_nets(graph), rotations=rotations)
        trace = {"direction": "down", "spacing": {"component_gap": 4},
                 "trunk_guides": {}, "transport_prediction": {},
                 "products": [{"source": src, "planned_transport": "hierarchical_tree"}]}
        configure_trees(router, [src], 4, horizontal=True)
        self.assertTrue(router.route_all(fanout_first=True)[0])
        record_routes(trace, router)
        self.assertEqual(trace["routed_clusters"], {src: 2})
        self.assertEqual(trace["transport_prediction"]["tree_applied"], 1)
        validate_layout(graph, {"components": build_tc_comps(graph, positions, rotations=rotations),
                                "wires": router.export_wires()})

    def test_virtual_transport_crossings(self):
        horizontal = (0, 4, 16, 4)
        crossing = (7, 0, 7, 8)
        parallel = (2, 5, 14, 5)
        self.assertTrue(_segments_cross(horizontal, crossing))
        self.assertFalse(_segments_cross(horizontal, parallel))
        self.assertEqual(
            _pair_intersections((crossing,), ((1, horizontal),)),
            {1: 1},
        )
        self.assertEqual(
            _normalize_segments((
                (0, 0, 4, 0), (3, 0, 8, 0), (8, 0, 10, 0),
                (3, 7, 3, 7), (5, 2, 5, 9),
            )),
            ((0, 0, 10, 0), (5, 2, 5, 9)),
        )
        self.assertAlmostEqual(
            _cross_penalty({1: 1, 2: 5, 3: 10}),
            1 + 5 ** 0.5 + 10 ** 0.5,
        )

    def test_register_loop(self):
        g = TCNetlist("feedback")
        data = g.cc_input(8, "data")
        r = g.register(8)
        g.wire_register(r, g.const(1, 1), g.add(data, r, 8))
        g.cc_output(r, 8, "q")
        self.layout(g)

    def test_decoder(self):
        g = TCNetlist("decoder")
        for index, value in enumerate(g.decoder(g.cc_input(2, "in"))):
            g.cc_output(value, 1, f"out{index}")
        self.layout(g)

    def test_native_memory_stacks(self):
        for top in ("multiport_ram", "native_dram", "native_ram"):
            with self.subTest(top=top):
                source = Path("examples") / f"{top}.v"
                graph, _ = map_yosys_to_tc(*run_yosys_to_json([str(source)], top))
                board, trace = self.layout(graph)
                self.assertEqual(trace["direction"], "right")
                parts = board["components"]
                ram, = [c for c in parts if c["kind"] == "ram"]
                from verilog2tc.tc_route import MazeRouter
                owner, = [n for n in graph.nodes if n["kind"] in ("sram", "sram_bank")]
                keep = ram_clearance(graph, {owner["id"]: ram["pos"]})
                x, y = ram["pos"]
                self.assertIn((x+15, y+8), keep)
                self.assertIn((x, y+9), keep)
                for wire in board["wires"]:
                    for a, b in zip(wire["points"], wire["points"][1:]):
                        self.assertTrue(keep.isdisjoint(MazeRouter._walk(a, b)))
                for c in parts:
                    if c["kind"] in ("load_port", "store_port"):
                        self.assertEqual(c["pos"][0], ram["pos"][0])
                    elif c["kind"] in ("mux_word", "concatenator_2"):
                        self.assertLess(c["pos"][0], ram["pos"][0])


    def test_register_bank_and_shared_feedback(self):
        g = TCNetlist("writeback")
        src = g.cc_input(16, "data")
        enable = g.cc_input(1, "en")
        regs = [g.register(16, label=f"r{i}") for i in range(8)]
        data = g.add(regs[0], src, 16)
        for i, node in enumerate(regs):
            g.instance_paths[node] = (f"registers[{i}]",)
            g.wire_register(node, enable, data)
            g.cc_output(node, 16, f"q{i}")
        board, trace = self.layout(g)
        self.assertIn(data, trace["routed_trunks"])
        self.assertIn(tuple(regs), trace["register_banks"])
        pts = [board["components"][r]["pos"] for r in regs]
        self.assertEqual(len({(x-a,y-b) for (a,b),(x,y) in zip(pts, pts[1:])}), 1)
        info = next(p for p in trace["products"] if p["source"] == data)
        self.assertTrue(any(t["feedback"] for t in info["consumers"]))
        plan = plan_products(g, analyze_nets(g))
        self.assertLess(info["trunk_stage"], plan.rank[regs[0]])
        self.assertGreater(plan.rank[data], plan.rank[regs[0]])

    def test_spacing_tracks_cut_pressure(self):
        config = ConfigResolver.resolve(mode="pcl").config
        def get_plan(count):
            g = TCNetlist("pressure")
            for i in range(count):
                src = g.cc_input(8, f"a{i}")
                g.cc_output(src, 8, f"q{i}")
            return plan_products(g, analyze_nets(g))
        small, large = get_plan(2), get_plan(80)
        base, clear = _spacing(small, config, 0)
        gap, expanded = _spacing(large, config, 0)
        self.assertGreater(gap, base)
        self.assertGreater(expanded[0], clear[0])
        self.assertGreater(expanded[0], expanded[max(expanded)])
        large.connected = True
        tighter, reduced = _spacing(large, config, 2)
        self.assertLess(tighter, gap)
        self.assertLess(reduced[0], expanded[0])
        large.pressure[0] += 2
        _, retried = _spacing(large, config, 2)
        self.assertEqual(retried[0] - reduced[0], 2)
        self.assertEqual(retried[max(retried)], reduced[max(reduced)])

    def test_feedback_only_taps_stay_with_consumers(self):
        g = TCNetlist("feedback_bus")
        src = g.cc_input(16, "value")
        en = g.cc_input(1, "enable")
        regs = [g.register(16) for _ in range(8)]
        for i, r in enumerate(regs):
            g.instance_paths[r] = (f"bank[{i}]",)
        value = src
        for r in regs:
            value = g.add(value, r, 16)
        for r in regs:
            g.wire_register(r, en, value)
        g.cc_output(value, 16, "q")
        plan = plan_products(g, analyze_nets(g))
        self.assertEqual(len({plan.rank[r] for r in regs}), 1)
        self.assertLess(plan.trunks[value][0], plan.rank[regs[0]])
        self.assertTrue(all(back for p in plan.products if p.source == value
                            for n, _, back in p.taps if n in regs))
        self.layout(g)
