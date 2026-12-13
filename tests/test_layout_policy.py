from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from tools.benchmark_topology_builtins import chain, mux8, register_bank
from test_hierarchy_regions import hierarchy_graph
from verilog2tc.cli import main
from verilog2tc.tc_architecture import read_architecture
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_channels import route_channels
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_hierarchy_regions import HierarchyLayoutCache, hierarchy_floorplan
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_layout_invariants import check_invariants
from verilog2tc.tc_recovery import channel_recovery, StructureFailure
from verilog2tc.tc_strategy import candidate_cost
from verilog2tc.tc_route import RoutingFailure, route_and_emit
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_strategy import search_plan
from verilog2tc.tc_workshop import WorkshopError


class LayoutPolicyTests(unittest.TestCase):
    def test_auto_uses_network_pressure_and_budget_for_large_designs(self):
        graph = TCNetlist("large_shared_fanout")
        source = graph.cc_input(1, "source")
        shared = graph.not1(source)
        for index in range(100):
            graph.cc_output(shared, 1, f"y{index}")
        recognition = recognize(graph)
        config = replace(
            ConfigResolver.resolve(mode="auto").config,
            topology=replace(
                ConfigResolver.resolve(mode="auto").config.topology,
                flat_leaf_component_limit=96,
            ),
        )
        selected = search_plan(graph, recognition, config, "auto", "adaptive")
        self.assertEqual(selected.engines[0], "maze")
        self.assertEqual(float(selected.features["combinational_fraction"]), 1.0)
        self.assertGreater(selected.features["fanout_pressure"], 1)
        low_budget = replace(
            config,
            optimization=replace(
                config.optimization, routing_search_budget=4000,
            ),
        )
        bounded = search_plan(graph, recognition, low_budget, "auto", "adaptive")
        self.assertEqual(bounded.engines[0], "channels")
        self.assertNotIn("maze", bounded.engines)

    def test_accepted_feedback_rebuilds_geometry_from_final_readback(self):
        graph = chain()
        alternative_blob, _ = route_and_emit(
            graph, layout="channels", verbose=False,
        )
        alternative = parse_circuit_bytes(alternative_blob, legacy_fallback=False)
        feedback = {
            "selected": "routing_feedback",
            "candidate_accepted": True,
            "status": "accepted",
            "stages": [{"stage": "routing_feedback", "accepted": True}],
            "board_trials": 1,
            "astar_expansions": 0,
            "strategy": "test",
            "reason": "test proposal",
        }
        debug = {}
        with patch(
            "verilog2tc.tc_adaptive_topology.select_adaptive_board",
            return_value=(alternative, feedback),
        ):
            _, stats = route_and_emit(
                graph, layout="topology", topology_feedback=True,
                verbose=False, debug=debug,
            )
        self.assertEqual(stats["layout"], "topology-feedback")
        self.assertEqual(stats["adaptive_topology"]["status"], "accepted")
        trace = debug["trace"]
        self.assertEqual(trace["channels"], [])
        self.assertIn("topology", trace["base_plan"])
        self.assertTrue(trace["actual_wire_tracks"])
        self.assertTrue(all(
            track["net"] in debug["nets"] for track in trace["actual_wire_tracks"]
        ))
        self.assertEqual(
            trace["physical_routing"]["skeleton"]["kind"], "routing_skeleton",
        )
        self.assertEqual(debug["candidates"][-1]["name"], "topology-feedback")
        self.assertTrue(debug["candidates"][-1]["actual_routing"])

    def test_auto_cli_and_api_use_feedback(self):
        with patch("verilog2tc.cli.compile_verilog_to_tc") as compile_board:
            self.assertEqual(main(["test.v", "-o", "out"]), 0)
            self.assertTrue(compile_board.call_args.kwargs["topology_feedback"])
        _, stats = route_and_emit(mux8(), verbose=False)
        trace = stats["adaptive_topology"]
        self.assertGreater(trace["board_trials"], 0)
        self.assertLessEqual(trace["board_trials"], trace["board_trial_limit"])
        self.assertIn("baseline_cost", trace)
        self.assertLessEqual(trace["selected_cost"], trace["baseline_cost"])

    def test_final_objective_protects_baseline(self):
        def propose(graph, board, config):
            return board, {"candidate_accepted": True, "selected": "artificial"}
        with patch("verilog2tc.tc_adaptive_topology.select_adaptive_board", side_effect=propose):
            _, stats = route_and_emit(chain(), layout="topology", topology_feedback=True, verbose=False)
        trace = stats["adaptive_topology"]
        self.assertFalse(trace["candidate_accepted"])
        self.assertEqual(trace["fallback_code"], "quality")
        self.assertNotEqual(stats["layout"], "topology-feedback")

    def test_nested_cache_restores_guides_and_frames(self):
        g = hierarchy_graph()
        cache = HierarchyLayoutCache()
        rec = recognize(g)
        first, second = [hierarchy_floorplan(g, rec, LayoutConfig(), cache=cache) for _ in range(2)]
        def summaries(plan):
            return {tuple(x["scope"]): (x["members"], x["child_count"])
                    for x in plan.guides if x["kind"] == "hierarchy_macro"}
        self.assertEqual(len(summaries(first)), 6)
        self.assertEqual(summaries(first), summaries(second))
        self.assertEqual(first.frames, second.frames)
        self.assertEqual(first.slots, second.slots)
        self.assertGreater(cache.hits, 0)

    def test_cache_distinguishes_external_sharing(self):
        g = TCNetlist()
        a, b = (g.cc_input(1, label) for label in ("a", "b"))
        for name, sources in (("left", (a, a)), ("right", (a, b))):
            for i, source in enumerate(sources):
                out = g.cc_output(source, 1, name+str(i))
                g.instance_paths[out] = (name,)
        plan = hierarchy_floorplan(g, recognize(g), LayoutConfig())
        keys = {x["template_signature"] for x in plan.guides if x["kind"] == "hierarchy_macro"}
        self.assertEqual(len(keys), 2)

    def test_cache_distinguishes_child_partition(self):
        g = hierarchy_graph()
        for n, path in list(g.instance_paths.items()):
            if path[0] == "regfile":
                g.instance_paths[n] = path[:1]
        plan = hierarchy_floorplan(g, recognize(g), LayoutConfig())
        keys = {x["template_signature"] for x in plan.guides
                if x["kind"] == "hierarchy_macro" and x["depth"] == 1}
        self.assertEqual(len(keys), 2)

    def test_canvas_error_skips_spacing_and_next_plan_can_succeed(self):
        calls = []
        def inject(*args, **kwargs):
            calls.append(kwargs.get("feedback"))
            if len(calls) == 1:
                raise WorkshopError("over capacity")
            return route_channels(*args, **kwargs)
        with patch("verilog2tc.tc_route.route_channels", side_effect=inject):
            _, stats = route_and_emit(chain(), layout="channels", verbose=False)
        self.assertEqual(calls[:2], [0, 0])
        event = stats["search"]["rejections"][0]
        self.assertEqual((event["code"], event["action"]), ("canvas", "next_plan"))

    def test_electrical_failure_does_not_expand_spacing(self):
        calls = []
        def inject(*args, **kwargs):
            calls.append(kwargs.get("feedback"))
            if len(calls) == 1:
                raise AssertionError("LVS undriven input")
            return route_channels(*args, **kwargs)
        with patch("verilog2tc.tc_route.route_channels", side_effect=inject):
            _, stats = route_and_emit(chain(), layout="channels", verbose=False)
        self.assertEqual(calls[:2], [0, 0])
        self.assertEqual(stats["search"]["rejections"][0]["code"], "electrical")

    def test_readback_recovery_record_visible_without_debug(self):
        def bad_once(*args):
            if read.call_count == 1:
                raise ValueError("invalid readback")
            return read_architecture(*args)
        with patch("verilog2tc.tc_architecture.read_architecture", side_effect=bad_once) as read:
            _, stats = route_and_emit(chain(), layout="channels", target="architecture", verbose=False)
        report = stats["search"]
        json.dumps(report)
        event = report["rejections"][0]
        self.assertEqual((event["engine"], event["stage"], event["action"]),
                         ("channels", "export", "next_candidate"))
        self.assertFalse(report["whole_circuit_fallback"])

    def test_failure_report_survives_last_engine(self):
        debug = {}
        with patch("verilog2tc.tc_architecture.read_architecture", side_effect=ValueError("bad board")):
            with self.assertRaises(RoutingFailure):
                route_and_emit(chain(), layout="channels", target="architecture", verbose=False, debug=debug)
        self.assertEqual(debug["search"]["completion"], "failed")
        self.assertEqual(debug["search"]["rejections"][-1]["action"], "stop")

    def test_weight_and_pressure_can_outweigh_length(self):
        cfg = LayoutConfig()
        _, stats = route_and_emit(chain(), layout="channels", verbose=False)
        base = stats["layout_metrics"]
        short = dict(base, wire_length=base["wire_length"]-1, wire_crossings=1)
        long = dict(base, wire_crossings=0)
        count = stats["components"]
        self.assertLess(candidate_cost(long, cfg, count), candidate_cost(short, cfg, count))
        weights = replace(cfg.optimization.layout_weights, crossing=0)
        cfg = replace(cfg, optimization=replace(cfg.optimization, layout_weights=weights))
        self.assertLess(candidate_cost(short, cfg, count), candidate_cost(long, cfg, count))
        short["congestion"] = dict(short["congestion"], channel_overflow_count=1)
        self.assertLess(candidate_cost(long, cfg, count), candidate_cost(short, cfg, count))

    def test_feedback_shared_across_auto_engines(self):
        config = replace(LayoutConfig(), effort="thorough")
        _, stats = route_and_emit(mux8(), config=config, verbose=False)
        report = stats["search"]
        self.assertGreater(len(report["attempts"]), 1)
        trials = sum(t["board_trials"] for t in report["feedback_trials"])
        self.assertGreater(trials, 0)
        self.assertLessEqual(trials, 4)
        self.assertEqual(stats["layout_metrics"]["score"],
                         min(a["rank"][1] for a in report["attempts"] if "rank" in a))

    def test_bank_cache_and_missing_pitch_repair(self):
        g = register_bank()
        g.instance_paths = {n: ("bank",) for n in range(len(g.nodes))}
        rec = recognize(g)
        cache = HierarchyLayoutCache()
        first = hierarchy_floorplan(g, rec, LayoutConfig(), cache=cache)
        original = [list(group) for group in first.equidistant_y]
        self.assertTrue(original)
        first.equidistant_y.clear()
        second = hierarchy_floorplan(g, rec, LayoutConfig(), cache=cache)
        self.assertEqual(second.equidistant_y, original)
        self.assertEqual(first.frames, second.frames)
        bank = next(item for item in rec.structures if item.kind == "register_bank")
        distorted = dict(first.slots)
        x, y = distorted[bank.nodes[1]]
        distorted[bank.nodes[1]] = (x, y+1)
        failure = next(f for f in check_invariants(g, rec, distorted)
                       if f.name == "uniform_pitch" and not f.passed)
        code, action, repaired = channel_recovery(StructureFailure(failure), first, rec, True)
        self.assertEqual((code, action), ("structure", "restore_pitch"))
        self.assertEqual(first.equidistant_y, [])
        self.assertIn(original[0], repaired.equidistant_y)
        self.assertEqual(repaired.slots, first.slots)

    def test_auto_fast_does_not_start_physical_feedback(self):
        with patch("verilog2tc.tc_adaptive_topology.select_adaptive_board") as search:
            _, stats = route_and_emit(mux8(), config=replace(LayoutConfig(), effort="fast"), verbose=False)
        search.assert_not_called()
        self.assertEqual(stats["adaptive_topology"]["board_trials"], 0)
        self.assertEqual(stats["adaptive_topology"]["reason"], "fast_auto_no_extra_routing")

    def test_refinement_timeout_keeps_verified_export(self):
        from verilog2tc.tc_search_budget import PhaseTimeout
        with patch("verilog2tc.tc_adaptive_topology.select_adaptive_board",
                   side_effect=PhaseTimeout("refinement time budget exhausted")):
            _, stats = route_and_emit(mux8(), verbose=False)
        report = stats["search"]
        self.assertEqual(report["rejections"][-1]["code"], "budget")
        self.assertIn("feedback_rollback", report["fallback_scopes"])
        self.assertFalse(report["whole_circuit_fallback"])
        self.assertEqual(stats["adaptive_topology"]["status"], "stable_retained")
