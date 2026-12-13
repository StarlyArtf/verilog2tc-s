import unittest
from unittest.mock import patch

from tools.benchmark_topology_builtins import chain, mux8, register_bank
from verilog2tc.tc_architecture import read_architecture
from verilog2tc.tc_channels import route_channels
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_hierarchy_regions import hierarchy_floorplan
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_invariants import check_invariants, mandatory_failures
from verilog2tc.tc_route import RoutingFailure, build_tc_comps, route_and_emit
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tc_validation import validate_layout


def split_bank():
    graph = register_bank()
    for i, (node, path) in enumerate(list(graph.instance_paths.items())):
        if i % 2 == 0:
            graph.instance_paths[node-1] = path
    return graph


class LayoutRecoveryTests(unittest.TestCase):
    def test_feedback_budget_shared_between_stages(self):
        for effort, limit in (("fast", 1), ("normal", 2), ("thorough", 4)):
            with self.subTest(effort=effort):
                config = ConfigResolver.resolve(mode="topology", cli_overrides={"effort": effort}).config
                _, stats = route_and_emit(mux8(), layout="topology", config=config,
                                          topology_feedback=True, verbose=False)
                trace = stats["adaptive_topology"]
                used = sum(stage["trace"]["budget"]["board_trials"] for stage in trace["stages"])
                self.assertGreater(used, 0)
                self.assertEqual(used, trace["board_trials"])
                self.assertLessEqual(used, limit)
                self.assertLessEqual(trace["astar_expansions"], trace["astar_limit"])

    def test_split_bank_preserves_pitch_and_provenance(self):
        g = split_bank()
        original = g.instance_paths.copy()
        config = ConfigResolver.resolve(mode="auto").config
        recognition = recognize(g)
        for strategy in ("balanced", "connectivity"):
            plan = hierarchy_floorplan(g, recognition, config, strategy=strategy)
            self.assertFalse(mandatory_failures(check_invariants(g, recognition, plan.slots)))
            pos, wires = route_channels(g, floorplan=plan, config=config, net_info=analyze_nets(g))
            self.assertFalse(mandatory_failures(check_invariants(g, recognition, pos)))
            validate_layout(g, {"components": build_tc_comps(g, pos), "wires": wires})
            self.assertEqual(original, g.instance_paths)

    def test_readback_retries_same_backend(self):
        debug = {}
        def first_bad(*args):
            if read.call_count == 1:
                raise ValueError("injected readback failure")
            return read_architecture(*args)
        with patch("verilog2tc.tc_architecture.read_architecture", side_effect=first_bad) as read:
            route_and_emit(chain(), layout="channels", fallback="strict",
                           target="architecture", verbose=False, debug=debug)
        self.assertEqual(read.call_count, 2)
        self.assertTrue(any("injected" in record["error"] for record in debug["rejected"]))

    def test_no_export_when_every_readback_fails(self):
        with patch("verilog2tc.tc_architecture.read_architecture", side_effect=ValueError("invalid")) as read:
            with self.assertRaises(RoutingFailure):
                route_and_emit(chain(), layout="channels", fallback="strict",
                               target="architecture", verbose=False)
        self.assertGreater(read.call_count, 1)

    def test_rejected_feedback_keeps_verified_baseline(self):
        g = chain()
        def propose(graph, board, config):
            return board, {"candidate_accepted": True, "selected": "test"}
        def second_bad(*args):
            if read.call_count == 2:
                raise ValueError("invalid replacement")
            return read_architecture(*args)
        with patch("verilog2tc.tc_architecture.read_architecture", side_effect=second_bad) as read, \
             patch("verilog2tc.tc_adaptive_topology.select_adaptive_board", side_effect=propose):
            _, stats = route_and_emit(g, layout="topology", target="architecture",
                                      topology_feedback=True, verbose=False)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(stats["adaptive_topology"]["status"], "stable_retained")
        self.assertNotEqual(stats["layout"], "topology-feedback")

    def test_sram_read_modify_write_and_async_cycle(self):
        g = TCNetlist()
        addr = g.cc_input(32, "addr")
        ram = g._add("sram", 8, [], [256])
        update = g.inc(ram, 8)
        one = g.const(1, 1)
        g.nodes[ram]["inputs"] = [one, addr, one, addr, update]
        g.cc_output(ram, 8, "q")
        nets = analyze_nets(g)
        self.assertTrue(nets[update].feedback)
        self.assertFalse(nets[addr].feedback)
        self.assertTrue(any(s.kind == "feedback" and ram in s.nodes for s in recognize(g).structures))
        out, state, _ = g.step({"addr": 5})
        self.assertEqual(out["q"], 0)
        self.assertEqual(g.step({"addr": 5}, state)[0]["q"], 1)
        g.nodes[ram]["inputs"][1] = update
        with self.assertRaises(ValueError):
            g.topo_order()

    def test_impossible_order_skips_spacing_retries(self):
        g = split_bank()
        plan = hierarchy_floorplan(g, recognize(g), ConfigResolver.resolve(mode="auto").config)
        bank = next(item for item in recognize(g).structures if item.kind == "register_bank")
        a, b = bank.nodes[1:3]
        plan.slots[a], plan.slots[b] = plan.slots[b], plan.slots[a]
        debug = {}
        with patch("verilog2tc.tc_hierarchy_regions.hierarchy_floorplan", return_value=plan), \
             patch("verilog2tc.tc_route.route_channels", wraps=route_channels) as route:
            route_and_emit(g, layout="channels", verbose=False, debug=debug)
        self.assertFalse(any(call.kwargs.get("floorplan") is plan for call in route.call_args_list))
        self.assertTrue(any(item.get("stage") == "structure_preflight" for item in debug["rejected"]))

    def test_spacing_can_retry_transient_routing_failure(self):
        attempts = []
        def transient(*args, **kwargs):
            if kwargs.get("floorplan") is plan:
                attempts.append(kwargs["feedback"])
                if len(attempts) == 1:
                    raise RuntimeError("insufficient channel clearance")
            return route_channels(*args, **kwargs)

        g = split_bank()
        plan = hierarchy_floorplan(g, recognize(g), ConfigResolver.resolve(mode="auto").config)
        with patch("verilog2tc.tc_hierarchy_regions.hierarchy_floorplan", return_value=plan), \
             patch("verilog2tc.tc_route.route_channels", side_effect=transient):
            route_and_emit(g, layout="channels", verbose=False)
        self.assertEqual(attempts, [0, 1])

    def test_async_read_propagates_ancestry_but_write_inputs_do_not(self):
        g = TCNetlist()
        addr = g.cc_input(32, "addr")
        one = g.const(1, 1)
        source = g._add("sram", 32, [], [256])
        reader = g._add("sram", 32, [one, source, one, addr, addr], [256])
        g.nodes[source]["inputs"] = [one, addr, one, addr, reader]
        self.assertTrue(analyze_nets(g)[reader].feedback)
        g.nodes[reader]["inputs"] = [one, addr, one, source, addr]
        self.assertFalse(analyze_nets(g)[reader].feedback)
