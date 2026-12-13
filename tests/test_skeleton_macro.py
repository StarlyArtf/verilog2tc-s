import unittest
from dataclasses import replace
from unittest.mock import patch

from tools.benchmark_topology_builtins import chain, mux8, register_bank, ripple, shared_consumers
from tools.skeleton_observatory import _legacy_replay
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_layout_invariants import check_invariants, mandatory_failures
from verilog2tc.tc_macro_experiment import _read_placement
from verilog2tc.tc_macro_skeleton import (
    MacroSkeleton, assign_channels, build_macro_hypergraph, placement_offsets,
    plan_skeletons, propose_placements,
)
from verilog2tc.tc_physical_geometry import PhysicalPinAccess
from verilog2tc.tc_physical_macro import build_macro_tree
from verilog2tc.tc_pin_access import bounded_joint_access
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_skeleton_experiment import (
    SkeletonLevel, _frontier_proposals, _readback_tracks, _translated_internal, run_skeleton_layout,
)
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tc_validation import validate_layout


def _compile(graph):
    blob, _ = route_and_emit(graph, layout="topology", verbose=False)
    return parse_circuit_bytes(blob, legacy_fallback=False)


class SkeletonMacroTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.graph = shared_consumers()
        cls.board = _compile(cls.graph)
        cls.xy, cls.rot, cls.wires = _read_placement(cls.graph, cls.board)
        cls.nets = analyze_nets(cls.graph)
        cls.tree = build_macro_tree(cls.graph, recognize(cls.graph), depth=2)
        cls.edges = build_macro_hypergraph(cls.graph, cls.tree, cls.nets)

    def test_joint_access_backtracks_when_preferred_options_conflict(self):
        class Router:
            def _can_commit(self, net, points):
                return True

        pins = (
            PhysicalPinAccess(1, 0, 1, (0, 0), (1, 0), ((1, 0), (0, 1)), ()),
            PhysicalPinAccess(2, 0, 2, (2, 0), (1, 0), ((1, 0), (3, 0)), ()),
            PhysicalPinAccess(3, 0, 3, (4, 0), (3, 0), ((3, 0), (4, 1)), ()),
        )
        assigned, visits, error = bounded_joint_access(Router(), pins)
        self.assertIsNone(error)
        self.assertEqual(len({pin.access_point for pin in assigned}), 3)
        self.assertGreaterEqual(visits, 3)

    def test_conflicting_stub_is_distinct_from_search_budget(self):
        class Router:
            def _can_commit(self, net, points):
                return True

        pins = (
            PhysicalPinAccess(1, 0, 1, (0, 0), (1, 0), ((1, 0),), ()),
            PhysicalPinAccess(2, 0, 2, (2, 0), (1, 0), ((1, 0),), ()),
        )
        self.assertEqual(bounded_joint_access(Router(), pins)[2], "ACCESS_CONFLICT")
        self.assertEqual(bounded_joint_access(Router(), pins, budget=1)[2], "ROUTING_BUDGET_EXHAUSTED")

    def test_same_net_stubs_can_share_track_point(self):
        class Router:
            def _can_commit(self, net, points):
                return True

        pins = (
            PhysicalPinAccess(1, 0, 1, (0, 0), (1, 0), ((1, 0),), ()),
            PhysicalPinAccess(2, 0, 1, (2, 0), (1, 0), ((1, 0),), ()),
        )
        self.assertEqual(len(bounded_joint_access(Router(), pins)[0]), 2)

    def test_legacy_replay_accepts_real_alternative_with_evidence(self):
        graph = chain()
        replay = _legacy_replay(graph, _compile(graph))
        self.assertEqual(replay["legacy"]["status"], "fail")
        self.assertEqual(replay["unified"]["status"], "pass")
        self.assertTrue(any(item["code"] == "UNSUPPORTED_ACCESS_PATTERN"
                            and item["committed_access_points"] for item in replay["diagnostics"]))

    def test_hypergraph_retains_one_driver_all_loads_and_no_false_links(self):
        self.assertEqual(len({edge.net_id for edge in self.edges}), len(self.edges))
        for edge in self.edges:
            true = self.nets[edge.net_id]
            self.assertEqual(edge.driver.node, true.driver.node)
            self.assertEqual([(pin.node, pin.pin) for pin in edge.loads],
                             [(pin.node, pin.index) for pin in true.sinks])
            self.assertEqual(edge.width, true.width)

    def test_clock_hyperedge_does_not_change_group_ownership(self):
        graph = TCNetlist("clock_fanout")
        clock = graph.cc_input(1, "clock")
        for i in range(12):
            source = graph.cc_input(1, f"data{i}")
            graph.cc_output(graph.register(1, clock, source), 1, f"q{i}")
        nets = analyze_nets(graph)
        tree = build_macro_tree(graph, recognize(graph), depth=2)
        edge = next(edge for edge in build_macro_hypergraph(graph, tree, nets) if edge.net_id == clock)
        self.assertEqual(edge.fanout, 12)
        self.assertIn("clock", edge.roles)
        self.assertFalse(any(item.kind == "connected_region" for item in tree.children))

    def test_skeleton_offset_changes_initial_pin_anchored_coordinates(self):
        net = next(net for net in self.nets.values() if len(net.sinks) > 1)
        node = net.sinks[0].node
        rail = MacroSkeleton(net.id, "root", "TRUNK_AND_BRANCH", True, -12, -30, 30)
        first = placement_offsets({node}, self.nets, self.xy, self.rot, (rail,), mode="source")
        second = placement_offsets({node}, self.nets, self.xy, self.rot,
                                   (replace(rail, lane=-17),), mode="source")
        self.assertNotEqual(first, second)
        original = plan_skeletons(self.edges, self.nets, self.xy, self.rot)
        shifted = tuple(replace(item, lane=item.lane-6) for item in original)
        results = [{tuple(sorted(proposal.positions.items())) for proposal in propose_placements(
            self.graph, self.tree, self.nets, self.xy, self.rot, (choices,),
        )} for choices in (original, shifted)]
        self.assertTrue(all(results))
        self.assertNotEqual(*results)

    def test_sink_and_bidirectional_offsets_use_real_ports(self):
        net = next(net for net in self.nets.values() if len(net.sinks) > 1)
        node = net.sinks[0].node
        rail = MacroSkeleton(net.id, "root", "TRUNK_AND_BRANCH", True, -12, -30, 30)
        positions = dict(self.xy)
        outgoing = self.nets[node]
        moved = outgoing.sinks[0].node
        x, y = positions[moved]
        positions[moved] = x, y + 10
        first = dict(placement_offsets({node}, self.nets, self.xy, self.rot, (rail,), mode="both"))
        second = dict(placement_offsets({node}, self.nets, positions, self.rot, (rail,), mode="both"))
        self.assertEqual(first["source"], second["source"])
        self.assertNotEqual(first["sink"], second["sink"])
        self.assertNotEqual(first["bidirectional"], second["bidirectional"])

    def test_native_wide_net_uses_one_requested_track(self):
        g = TCNetlist("wide_atomic")
        n = g.cc_input(32, "wide")
        g.cc_output(n, 32, "lo")
        g.cc_output(n, 32, "hi")
        nets = analyze_nets(g)
        rail = MacroSkeleton(n, "root", "TRUNK_AND_BRANCH", True, 8, 0, 16)
        xy = {0:(0, 0), 1:(32, 0), 2:(32, 16)}
        tracks, channels = assign_channels((rail,), nets, xy, {})
        self.assertEqual(set(tracks), {n})
        self.assertEqual(channels[0]["required"], 1)

    def test_overflow_is_local_to_channel_scope(self):
        nets = self.nets
        ids = tuple(nets)[:2]
        rails = (MacroSkeleton(ids[0], "a", "TRUNK_AND_BRANCH", True, -30, -50, 50),
                 MacroSkeleton(ids[1], "b", "TRUNK_AND_BRANCH", True, 100, -50, 50))
        blocked = {(x, y) for x in range(-33, -26) for y in range(-150, 150)}
        _, reports = assign_channels(rails, nets, self.xy, self.rot, blocked)
        observed = {entry["id"]: entry["overflow"] for entry in reports}
        self.assertEqual(observed["a:vertical"], (ids[0],))
        self.assertEqual(observed["b:vertical"], ())

    def test_translated_internal_routes_preserve_edges_and_reject_torn_shape(self):
        identity = next(iter(self.nets))
        shifted = {node: (x+2, y-3) for node, (x, y) in self.xy.items()}
        locked = _translated_internal(self.nets, {identity}, self.xy, shifted, self.wires)
        original = [wire for wire in self.wires if wire["net_id"] == identity]
        self.assertEqual([w["points"] for w in locked],
                         [tuple((x+2, y-3) for x, y in w["points"]) for w in original])
        shifted[identity] = self.xy[identity]
        with self.assertRaisesRegex(ValueError, "internal endpoints split"):
            _translated_internal(self.nets, {identity}, self.xy, shifted, self.wires)

    def test_short_disconnected_segment_does_not_count_as_retained(self):
        net = next(iter(self.nets))
        record = {"net": net, "actual": True, "retained_span": ((100, 100), (101, 100))}
        self.assertFalse(_readback_tracks([record], self.graph, self.board)[0]["readback_retained"])

    def test_retained_frontier_shape_rebases_without_touching_unrelated_leaves(self):
        node = min(self.xy)
        candidate = {"id": "older", "moves": [{"macro": "macro", "members": [node], "delta": [2, -1]}],
                     "spine": []}
        shape, = _frontier_proposals([candidate], self.xy, self.nets, self.rot)
        x, y = self.xy[node]
        self.assertEqual(shape.positions[node], (x+2, y-1))
        self.assertEqual({n:p for n,p in shape.positions.items() if n != node},
                         {n:p for n,p in self.xy.items() if n != node})

    def test_bundle_tracks_keep_independent_net_id_in_bit_order(self):
        g = TCNetlist("split")
        left = g.cc_input(1, "a")
        right = g.cc_input(1, "b")
        g.cc_output(left, 1, "x")
        g.cc_output(right, 1, "y")
        g.signal_bits[left] = (("bits", 1, 0),)
        g.signal_bits[right] = (("bits", 0, 0),)
        nets = analyze_nets(g)
        rails = tuple(MacroSkeleton(net, "root", "ORDERED_BUNDLE", True, 8, 0, 20)
                      for net in (left, right))
        xy = {0:(0, 0), 1:(0, 8), 2:(32, 16), 3:(32, 24)}
        tracks, _ = assign_channels(rails, nets, xy, {})
        self.assertCountEqual(tracks, (left, right))
        self.assertLess(tracks[right].coordinate, tracks[left].coordinate)

    def test_failed_transactions_leave_original_board_byte_semantics(self):
        with patch("verilog2tc.tc_skeleton_experiment._trial",
                   return_value=(None, {"code":"ROUTING_SEARCH_FAILED"}, 1, 0, 0)):
            result, trace = run_skeleton_layout(
                self.graph, self.board, self.board, LayoutConfig(), SkeletonLevel.H,
            )
        self.assertEqual(result, self.board)
        self.assertIsNone(trace["selected"])
        self.assertTrue(all(item["rolled_back"] for item in trace["candidates"]))

    def test_fixed_budget_and_seed_keep_layout_deterministic(self):
        first, a = run_skeleton_layout(self.graph, self.board, self.board, LayoutConfig(), SkeletonLevel.H)
        second, b = run_skeleton_layout(self.graph, self.board, self.board, LayoutConfig(), SkeletonLevel.H)
        self.assertEqual(first, second)
        self.assertEqual(a["candidates"], b["candidates"])
        self.assertLessEqual(a["budget"]["board_trials"], 4)
        self.assertLessEqual(a["budget"]["astar_expansions"], a["budget"]["astar_limit"])
        validate_layout(self.graph, first)

    def test_chain_has_no_shared_spine_experiment(self):
        graph = chain()
        before = _compile(graph)
        result, trace = run_skeleton_layout(graph, before, before, LayoutConfig(), SkeletonLevel.H)
        self.assertEqual(result, before)
        self.assertEqual(trace["budget"]["board_trials"], 0)

    def test_legal_output_keeps_rigid_invariants_and_original_electrical_pins(self):
        for graph in (register_bank(), ripple(3), mux8()):
            with self.subTest(name=graph.name):
                before = _compile(graph)
                result, trace = run_skeleton_layout(graph, before, before, LayoutConfig(), SkeletonLevel.H)
                validate_layout(graph, result)
                positions, _, _ = _read_placement(graph, result)
                self.assertFalse(mandatory_failures(check_invariants(graph, recognize(graph), positions)))
                self.assertEqual(trace["flatten"]["component_count_delta"], 0)


if __name__ == "__main__":
    unittest.main()
