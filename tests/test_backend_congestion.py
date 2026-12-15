"""Production backend regressions for shared routing and bounded floorplan repair."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.benchmark_topology_builtins import register_bank
from verilog2tc.cli import compile_verilog_to_tc
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_floorplan import schematic_plan
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_invariants import check_invariants, mandatory_failures
from verilog2tc.tc_route import MazeRouter, build_tc_comps, route_and_emit, RoutingFailure
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology_layout import layout_topology, TopologyRouteFailure
from verilog2tc.tc_validation import validate_layout
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


class DecoderBackends(unittest.TestCase):
    files = [str(Path(__file__).parent / "fixtures" / "decoder" / name)
             for name in ("Decoder.sv", "ImmGen.sv")]

    def test_canvas_planning_depends_on_real_target(self):
        # The balanced O2 tree fits on one row. Keep the original long chain
        # here to exercise the target-dependent folding path.
        graph, _ = map_yosys_to_tc(*run_yosys_to_json(self.files, "Decoder"), opt_level=0)
        recognition = recognize(graph)
        config = ConfigResolver.resolve(mode="channels").config
        folded = schematic_plan(graph, recognition, config)
        self.assertFalse(folded.canvas_trials[0]["fits"])
        selected = next(t for t in folded.canvas_trials if t.get("selected"))
        self.assertTrue(selected["fits"])
        self.assertIsNotNone(selected["row_limit"])
        self.assertEqual(set(folded.seeds) | set(folded.ports), set(range(len(graph.nodes))))
        self.assertFalse(mandatory_failures(check_invariants(
            graph, recognition, folded.seeds | folded.ports)))
        flat = schematic_plan(graph, recognition, replace(config, canvas_target="architecture"))
        self.assertTrue(flat.canvas_trials[0]["selected"])
        self.assertIsNone(flat.canvas_trials[0]["row_limit"])

    def test_independent_exports_and_equivalence(self):
        for mode in ("channels", "topology"):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                stats = compile_verilog_to_tc(
                    self.files, str(Path(tmp) / mode), layout=mode, fallback="strict",
                    layout_config=ConfigResolver.resolve(mode=mode).config,
                    topology_feedback=mode == "topology", verify=True, cycles=64, verbose=False)
                self.assertEqual(stats["search"]["selected_engine"], "pcl" if mode == "channels" else mode)
                self.assertFalse(stats["search"]["whole_circuit_fallback"])
                self.assertEqual(stats["verification"]["cycles_verified"], 64)
                self.assertEqual(stats["layout_metrics"]["mandatory_invariant_failures"], 0)
                self.assertLessEqual(max(stats["width"], stats["height"]), 1024)


class SharedRoutingTests(unittest.TestCase):
    def test_automatic_tree_order_without_precomputed_nets(self):
        g = TCNetlist()
        first = g.cc_input(8, "first")
        bus = g.cc_input(8, "bus")
        g.cc_output(first, 8, "point")
        for i in range(8):
            g.cc_output(bus, 8, f"out{i}")
        positions = {first: (0, 0), bus: (0, 16)}
        positions.update({n: (32, 8*(n-2)) for n in range(2, len(g.nodes))})
        router = MazeRouter(g, positions)
        with patch.object(router, "_route_net", wraps=router._route_net) as calls:
            self.assertTrue(router.route_all()[0])
        self.assertEqual(calls.call_args_list[0].args[0], bus)
        validate_layout(g, {"components": build_tc_comps(g, positions), "wires": router.export_wires()})

    def test_impossible_port_bank_stops_before_search(self):
        g = TCNetlist()
        source = g.cc_input(1, "in")
        for i in range(130):
            g.cc_output(source, 1, f"o{i}")
        with patch.object(MazeRouter, "route_all") as route:
            with self.assertRaisesRegex(RoutingFailure, "overflow"):
                route_and_emit(g, layout="channels", reserve_tracks=True, fallback="strict", verbose=False)
        route.assert_not_called()

    def run_fault(self, fail_repairs=False, iterations=2):
        g = register_bank()
        cfg = ConfigResolver.resolve(mode="topology").config
        cfg = replace(cfg, topology=replace(cfg.topology, flat_leaf_component_limit=2),
                      optimization=replace(cfg.optimization, local_refinement_iterations=iterations))
        initial = MazeRouter.route_all
        attempts = []

        def interrupted(router, *args, **kwargs):
            attempts.append(kwargs)
            if len(attempts) == 1:
                self.assertTrue(initial(router, *args, **kwargs)[0])
                net = next(n for n, info in router.nets.items() if len(info.sinks) == 1)
                router._uncommit_net(net)
                router.failed_nets = (net,)
                return False, 1
            self.assertTrue(kwargs["locked_nets"])
            self.assertTrue(kwargs["active_nets"].isdisjoint(kwargs["locked_nets"]))
            self.assertLessEqual(router.expansion_limit, cfg.routing.search_budget)
            if fail_repairs:
                return False, 1
            return initial(router, *args, **kwargs)

        with patch.object(MazeRouter, "route_all", interrupted):
            if fail_repairs:
                with self.assertRaises(TopologyRouteFailure):
                    layout_topology(g, cfg, allow_global_relayout=False)
                self.assertLessEqual(len(attempts), iterations+1)
                return len(attempts)
            layout = layout_topology(g, cfg, allow_global_relayout=False)
        event = layout.trace["spacing"]["events"][-1]
        self.assertTrue(event["accepted"])
        self.assertEqual(len(event["expanded"]), 1)
        self.assertTrue(set(event["failed_nets"]) <= set(event["rerouted"]))
        self.assertTrue(layout.trace["independent_completion"])
        self.assertFalse(mandatory_failures(check_invariants(g, recognize(g), layout.positions)))
        validate_layout(g, {"components": build_tc_comps(g, layout.positions), "wires": layout.wires})

    def test_repair_retains_unaffected_trees_and_bank_pitch(self):
        self.run_fault()

    def test_failed_repair_is_bounded_and_does_not_switch_backend(self):
        self.assertGreater(self.run_fault(True), 1)
        self.assertEqual(self.run_fault(True, 0), 1)
