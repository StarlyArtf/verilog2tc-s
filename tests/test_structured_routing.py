import unittest

from verilog2tc.tc_binary import build_custom_component_header, parse_circuit_bytes, serialize_circuit_v16
from verilog2tc.tc_geometry import cleanup_wires
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import build_tc_comps
from verilog2tc.tc_routing_skeleton import RoutingChannel, SchematicTrack, TrackRequest, assign_ordered_tracks
from verilog2tc.tc_structured_routing import StructuredRouter, inspect_routes
from verilog2tc.tc_validation import validate_layout


class StructuredRoutingTests(unittest.TestCase):
    def test_closed_intervals_reuse_lanes_only_when_disjoint(self):
        channel = RoutingChannel("shared", (0, 0, 25, 4), False, (1, 2))
        requests = [TrackRequest(0, 0, 5), TrackRequest(1, 5, 9), TrackRequest(2, 6, 12)]
        assigned, overflow = assign_ordered_tracks(channel, requests)
        self.assertEqual([assigned[i].coordinate for i in range(3)], [1, 2, 1])
        _, overflow = assign_ordered_tracks(channel, requests + [TrackRequest(3, 7, 8)])
        self.assertEqual(overflow, (3,))

    def test_bit_order_survives_permuted_requests(self):
        channel = RoutingChannel("bus", (0, 0, 25, 4), False, (1, 2, 3))
        requests = [TrackRequest(i, 0, 15, bus="data", bit=i) for i in (2, 0, 1)]
        assigned, overflow = assign_ordered_tracks(channel, requests)
        self.assertEqual(overflow, ())
        self.assertEqual([assigned[i].coordinate for i in range(3)], [1, 2, 3])

    @staticmethod
    def _crossing_fixture():
        g = TCNetlist()
        a = g.cc_input(1, "a")
        b = g.cc_input(1, "b")
        g.cc_output(a, 1, "y")
        g.cc_output(b, 1, "z")
        positions = {0: (0, 0), 1: (0, 16), 2: (36, 0), 3: (36, 16)}
        def wire(points):
            return {"points": points, "start": points[0], "end": points[-1], "color": 4}
        board = {"components": build_tc_comps(g, positions), "wires": [
            wire([(3, 0), (9, 0), (9, 20), (28, 20), (28, 0), (33, 0)]),
            wire([(3, 16), (33, 16)]),
        ]}
        return g, a, board

    def test_metrics_and_transaction_use_fixed_physical_board(self):
        g, a, board = self._crossing_fixture()
        data = serialize_circuit_v16(build_custom_component_header(1), board["components"], board["wires"])
        board = parse_circuit_bytes(data)
        read = inspect_routes(g, board, {})
        self.assertEqual(read.metrics["wire_crossing_count"], 2)
        self.assertEqual(read.pairs, {(0, 1): 2})
        router = StructuredRouter(g, board, {})
        before = router.paths()
        declined = router.try_routes([a], lambda net: False)
        self.assertFalse(declined)
        self.assertEqual(router.paths(), before)
        router.hotspots(1)
        changed = {**board, "wires": router.wires()}
        self.assertEqual(validate_layout(g, changed).crossings, 0)
        self.assertEqual(changed["components"], board["components"])



    def test_actual_reserved_lane_moves_a_route_without_shorting_neighbor(self):
        outcomes = []
        for lane in (3, 5):
            g, src, board = self._crossing_fixture()
            router = StructuredRouter(g, board, {})
            track = SchematicTrack(src, "test channel", False, lane, 10, 27, ())
            self.assertTrue(router.try_routes([src], router.build_tree, {src:track}))
            self.assertFalse(router._can_use_cell(17, lane, 0, 1))
            after = {**board,"wires":router.wires()}
            self.assertEqual(validate_layout(g, after).crossings, 0)
            outcomes.append(after["wires"])
        self.assertNotEqual(*outcomes)

    def test_same_net_overlapping_coincident_edges_are_canonicalized(self):
        wires = [
            {"start": (3, 0), "end": (10, 0), "points": [(3, 0), (10, 0)], "color": 4},
            {"start": (10, 0), "end": (3, 0), "points": [(10, 0), (3, 0)], "color": 4},
            {"start": (10, 0), "end": (14, 0), "points": [(10, 0), (14, 0)], "color": 4},
        ]
        clean = cleanup_wires(wires, {(3, 0), (14, 0)})
        self.assertEqual([w["points"] for w in clean], [[(3, 0), (14, 0)]])

    def test_fanout_metrics_count_shared_trunk_once(self):
        g = TCNetlist()
        a = g.cc_input(1,"a")
        g.cc_output(a,1,"x")
        g.cc_output(a,1,"y")
        pos = {0:(0,0),1:(40,0),2:(40,16)}
        def wire(*points):
            return {"start":points[0],"end":points[-1],"points":list(points),"color":4}
        board = {"components":build_tc_comps(g,pos),"wires":[
            wire((3,0),(19,0)),wire((19,0),(37,0)),wire((19,0),(19,16),(37,16))
        ]}
        report = inspect_routes(g,board,{})
        self.assertEqual(report.nets[a]["branches"],1)
        self.assertEqual(report.nets[a]["shared_length"],16)
        self.assertEqual(report.nets[a]["length"],68)
        self.assertEqual(report.metrics["wire_crossing_count"],0)

    def test_local_search_respects_the_unrelated_region_barrier(self):
        g, _, board = self._crossing_fixture()
        router = StructuredRouter(g, board, {"regions":{"obstacle":(8,-3,10,3)}})
        # A local fragment may not search through an unrelated region occupying its entire box.
        self.assertIsNone(router._local_access(0,{(3,0)},(13,0)))
        self.assertIsNone(router.local_box)

    def test_repeat_routing_is_deterministic(self):
        g, _, board = self._crossing_fixture()
        results = []
        for _ in range(2):
            router = StructuredRouter(g,board,{})
            router.hotspots(2)
            router.readable()
            results.append(router.wires())
        self.assertEqual(*results)
