import unittest

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_network_topology import analyze_network_topology
from verilog2tc.tc_signal_geometry import build_skeletons
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology import analyze_nets


class SignalGeometryTests(unittest.TestCase):
    @staticmethod
    def fixture():
        graph = TCNetlist("skeleton")
        source = graph.cc_input(1, "shared")
        sinks = [graph.cc_output(source, 1, f"y{index}") for index in range(6)]
        nets = analyze_nets(graph)
        topology = analyze_network_topology(graph, nets, recognize(graph))
        wires = [
            {"net_id": source, "points": [(3, 0), (30, 0)]},
            {"net_id": source, "points": [(20, 0), (20, 8), (29, 8)]},
            {"net_id": source, "points": [(30, 0), (30, 16), (29, 16)]},
        ]
        return graph, source, sinks, nets, topology, wires

    def test_longest_segment_is_trunk_and_other_segments_are_branches(self):
        _, source, _, nets, topology, wires = self.fixture()
        skeletons = build_skeletons(wires, nets, topology)
        bone = skeletons[source]
        self.assertEqual(bone.trunk, ((3, 0), (30, 0)))
        self.assertEqual(len(bone.branches), 2)
        self.assertTrue(bone.role)
        self.assertEqual(bone.width, 1)

    def test_real_vertices_and_trunk_cells_are_access_points(self):
        _, source, _, nets, topology, wires = self.fixture()
        bone = build_skeletons(wires, nets, topology)[source]
        self.assertIn((3, 0), bone.connected_pins)
        self.assertIn((30, 0), bone.connected_pins)
        self.assertIn((20, 0), bone.access_points)
        self.assertIn((20, 0), bone.junctions)
        self.assertTrue(bone.occupied)

    def test_skeleton_translation_moves_real_geometry(self):
        _, source, _, nets, topology, wires = self.fixture()
        bone = build_skeletons(wires, nets, topology)[source]
        moved = bone.translate(5, 2)
        self.assertEqual(moved.net_id, bone.net_id)
        self.assertEqual(moved.bounds[0], bone.bounds[0] + 5)
        self.assertEqual(moved.bounds[1], bone.bounds[1] + 2)
        self.assertEqual(moved.trunk[0], (bone.trunk[0][0] + 5, bone.trunk[0][1] + 2))
        self.assertNotEqual(moved.occupied, bone.occupied)


if __name__ == "__main__":
    unittest.main()
