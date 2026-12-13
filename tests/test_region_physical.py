import unittest
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

from tools.benchmark_topology_builtins import chain, register_bank
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_channels import route_channels
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_geometry import footprint
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_region_physical import (
    check_grid, grid_capacity, interface_bands, physical_report, refine_units, reroute_unit,
)
from verilog2tc.tc_regions import regional_plan
from verilog2tc.tc_route import Candidate, MazeRouter, build_tc_comps, route_and_emit
from verilog2tc.tc_strategy import structured_columns
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_validation import validate_layout
from verilog2tc.tc_workshop import WorkshopError


def fixture():
    graph = TCNetlist()
    for i in range(2):
        a = graph.cc_input(8, f"in{i}")
        graph.cc_output(graph.neg(a, 8), 8, f"out{i}")
    recognition = recognize(graph)
    config = LayoutConfig()
    trace = {"regional": {}}
    pos, wires = route_channels(graph, columns=[[0, 3], [1, 4], [2, 5]], config=config,
                                net_info=recognition.nets, trace=trace)
    board = dict(components=build_tc_comps(graph, pos), wires=wires)
    validate_layout(graph, board)
    base = Candidate("base", pos, board, {}, trace, 1.0)
    move = (0, "single:1", 1, 0, (1,), (0, 1))
    return graph, recognition, config, base, move


class PhysicalRegionTests(unittest.TestCase):
    def test_only_incident_routes_are_replaced(self):
        g, rec, cfg, base, move = fixture()
        old = deepcopy(base)
        pos, wires = reroute_unit(g, rec, base, cfg, move, [5000])
        validate_layout(g, dict(components=build_tc_comps(g, pos), wires=wires))
        self.assertEqual({n for n in pos if pos[n] != base.positions[n]}, {1})
        self.assertEqual([w for w in wires if w["net_id"] not in move[-1]],
                         [w for w in base.circuit["wires"] if w["net_id"] not in move[-1]])
        self.assertEqual(base, old)

    def test_failed_route_and_worse_score_retain_snapshot(self):
        g, rec, cfg, base, move = fixture()
        old = deepcopy(base)
        for mode in ("unroutable", "worse", "improved"):
            candidates, trials = [base], []

            def assess(name, pos, wires, trace, seconds):
                board = dict(components=build_tc_comps(g, pos), wires=wires)
                validate_layout(g, board)
                return Candidate(name, pos, board, {}, trace, 0.9 if mode == "improved" else 1.1)

            with patch("verilog2tc.tc_region_physical._trial_moves", return_value=[move]):
                if mode == "unroutable":
                    with patch.object(MazeRouter, "_route_net", return_value=False):
                        refine_units(g, rec, cfg, base, assess, candidates, trials)
                else:
                    refine_units(g, rec, cfg, base, assess, candidates, trials)
            self.assertEqual(base, old)
            self.assertEqual(len(candidates), 2 if mode == "improved" else 1)
            self.assertEqual(trials[0]["accepted"], mode == "improved")
            if mode != "improved":
                self.assertIn("reason", trials[0])

    def test_canvas_pruning_precedes_lane_allocation(self):
        cfg = LayoutConfig()
        cfg = replace(cfg, canvas_target="foundry")
        cols, rows = grid_capacity(cfg)
        slots = {0: (0, 0), 1: (cols, rows)}
        with self.assertRaisesRegex(WorkshopError, "lower bound"):
            check_grid(slots, cfg)
        check_grid(slots, replace(cfg, canvas_target="architecture"))
        with patch("verilog2tc.tc_channels.Tracks.available", side_effect=AssertionError("late check")):
            g = chain()
            narrow = replace(cfg, geometry=replace(cfg.geometry, preferred_layer_gap=200))
            with self.assertRaisesRegex(WorkshopError, "overflow x="):
                route_channels(g, columns=[[n["id"]] for n in g.nodes], config=narrow)

    def test_real_readback_terminals_and_unique_ownership(self):
        g = register_bank()
        a, b = (g.cc_input(8, k) for k in "ab")
        sel = g.cc_input(1, "sel")
        g.cc_output(g.mux(sel, g.add(a, b, 8), g.orw(a, b, 8)), 8, "y")
        debug = {}
        blob, stats = route_and_emit(g, verbose=False, debug=debug)
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        validate_layout(g, board)
        rec = recognize(g)
        report = physical_report(rec, board["components"])
        self.assertEqual(report, debug["physical_regions"])
        self.assertEqual(sorted(n for r in report["units"] for n in r["nodes"]), list(range(len(g.nodes))))
        region, = report["composites"]
        self.assertTrue(region["terminals"])
        for edge in region["terminals"]:
            incoming = edge["direction"] == "in"
            c = board["components"][edge["sink"] if incoming else edge["net"]]
            shape = footprint(c["kind"], c["pos"], c["rot"])
            self.assertEqual(edge["point"], shape.inputs[edge["index"]] if incoming else shape.output)
            x, y = edge["point"]
            l, t, r, bottom = region["bounds"]
            self.assertTrue(l <= x <= r and t <= y <= bottom)
        self.assertEqual(stats["layout_metrics"]["mandatory_invariant_failures"], 0)

    def test_local_template_fallback_keeps_bank_and_respects_strict(self):
        graph = register_bank()
        y = graph.cc_input(1, "x")
        for _ in range(4):
            y = graph.not1(y)
        graph.cc_output(y, 1, "result")
        rec = recognize(graph)
        cfg = LayoutConfig()
        plan = structured_columns(graph, rec, cfg, 6)
        bank = next(s for s in rec.structures if s.kind == "register_bank")
        fixed = {n: plan.slots[n] for n in bank.nodes}
        with patch("verilog2tc.tc_regions._variants", return_value=()):
            result, report = regional_plan(graph, rec, cfg, 6, deepcopy(plan))
            self.assertTrue(report["local_repairs"])
            self.assertTrue(any(r.get("variant") == "local_pack" for r in report["regions"]))
            self.assertEqual(fixed, {n: result.slots[n] for n in bank.nodes})
            strict = replace(cfg, hierarchy=replace(cfg.hierarchy, local_fallback=False))
            with self.assertRaisesRegex(RuntimeError, "No local geometry"):
                regional_plan(graph, rec, strict, 6, deepcopy(plan))
        bands = interface_bands(rec, result.slots)
        self.assertTrue(bands)
        self.assertTrue(all(not rec.nets[n].feedback for n in bands))


    def test_long_chain_recovers_within_foundry(self):
        graph = TCNetlist()
        value = graph.cc_input(1, "a")
        for _ in range(230):
            value = graph.not1(value)
        graph.cc_output(value, 1, "y")
        debug = {}
        blob, stats = route_and_emit(graph, layout="topology", target="foundry", verbose=False, debug=debug)
        validate_layout(graph, parse_circuit_bytes(blob, legacy_fallback=False))
        self.assertLessEqual(max(stats["width"], stats["height"]), 1024)
        self.assertIn("global_relayout", stats["search"]["fallback_scopes"])
        self.assertTrue(debug["topology"]["canvas_recovery"]["local_repairs"])

    def test_band_preferences_change_tracks_without_moving_logical_pins(self):
        from verilog2tc.tc_floorplan import Floorplan
        graph = TCNetlist()
        a = graph.cc_input(8, "data")
        consumers = [graph.neg(a, 8) for _ in range(3)]
        for i, n in enumerate(consumers):
            graph.cc_output(n, 8, str(i))
        rec = recognize(graph)
        slots = {a: (0, 0)}
        for i, n in enumerate(consumers):
            slots[n] = (1, 2*i+2)
            slots[4+i] = (2, 2*i+2)
        plan = Floorplan(slots, {}, {}, {}, [], [], [])
        original = deepcopy(graph.nodes)
        results = []
        for interfaces in ({}, {a: 4}):
            plan.guides = [dict(kind="regional_bands", interfaces=interfaces)]
            trace = {}
            pos, wires = route_channels(graph, config=LayoutConfig(), net_info=rec.nets,
                                        floorplan=plan, trace=trace)
            validate_layout(graph, dict(components=build_tc_comps(graph, pos), wires=wires))
            results.append(trace["global_routes"][a]["band"])
        self.assertEqual(graph.nodes, original)
        self.assertEqual(results, [3, 4])

    def test_thorough_retains_standard_interface_variant(self):
        g = register_bank()
        a, b = (g.cc_input(8, k) for k in "ab")
        g.cc_output(g.mux(g.cc_input(1, "sel"), g.add(a, b, 8), g.orw(a, b, 8)), 8, "y")
        cfg = ConfigResolver.resolve(mode="auto", cli_overrides={"effort": "thorough"}).config
        debug = {}
        route_and_emit(g, config=cfg, fallback="local", verbose=False, debug=debug)
        candidates = {c["name"]: c for c in debug["candidates"]}
        standard = candidates["regional-standard-interface"]["regional"]
        extended = candidates["regional-interface"]["regional"]
        self.assertTrue(standard["interfaces"])
        self.assertLess(standard["candidate_limit"], extended["candidate_limit"])
