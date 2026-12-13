from dataclasses import replace
import unittest

from verilog2tc.tc_floorplan import schematic_plan
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_layout_debug import _net_wires
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_routing_skeleton import reserve_schematic_tracks
from verilog2tc.tc_structure import recognize
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


class LoweringProvenanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.design, cls.top = run_yosys_to_json(["tests/wide_vector_alu.v"], "ALU")

    def test_optimized_tree_preserves_logical_steps_and_live_pin_connections(self):
        graph, _ = map_yosys_to_tc(self.design, self.top)
        tree, = graph.mux_lowerings.values()
        self.assertEqual((tree.logical_width, tree.element_width, tree.depth), (512, 32, 4))
        self.assertEqual(len(tree.steps), 15)
        self.assertEqual(sum(step.component is not None for step in tree.steps), 11)
        self.assertEqual(tree.steps[-1].selection_range, (0, 16))
        for step in tree.steps:
            if step.component is not None:
                self.assertEqual(graph.nodes[step.component]["inputs"], list(step.inputs))
        retained = graph.prune_unused()
        self.assertEqual(retained.mux_lowerings, graph.mux_lowerings)

    def test_invalid_tree_pin_downgrades_to_inference(self):
        graph, _ = map_yosys_to_tc(self.design, self.top)
        found = recognize(graph)
        chosen = [item for item in found.structures if item.hints.get("source") == "compiler_provenance"]
        self.assertTrue(any(item.kind == "mux_tree" for item in chosen))
        name, tree = next(iter(graph.mux_lowerings.items()))
        root = tree.steps[-1]
        graph.mux_lowerings[name] = replace(
            tree, steps=(*tree.steps[:-1], replace(root, inputs=(root.component, *root.inputs[1:])))
        )
        found = recognize(graph)
        self.assertFalse(any(item.hints.get("source") == "compiler_provenance" for item in found.structures))
        self.assertEqual(sorted(found.root.leaf_nodes()), list(range(len(graph.nodes))))

    def test_selector_bus_reserves_ordered_distinct_tracks(self):
        graph, _ = map_yosys_to_tc(self.design, self.top)
        recognition = recognize(graph)
        plan = schematic_plan(graph, recognition, LayoutConfig())
        enabled = reserve_schematic_tracks(graph, recognition, plan)
        without_bus = reserve_schematic_tracks(graph, recognition, plan, use_logical_buses=False)
        bus, = recognition.logical_buses.values()
        tracks = [enabled[net] for _, net in bus]
        self.assertEqual([track.kind for track in tracks], ["Logical Bus"] * 4)
        self.assertEqual(len({track.coordinate for track in tracks}), 4)
        self.assertEqual(len({track.vertical for track in tracks}), 1)
        self.assertEqual([track.coordinate for track in tracks],
                         sorted(track.coordinate for track in tracks))
        self.assertNotEqual(enabled, without_bus)

    def test_alu_selector_bus_survives_refinement_inside_board_height(self):
        graph, _ = map_yosys_to_tc(self.design, self.top)
        plain, ordered = {}, {}
        _, baseline = route_and_emit(graph, layout="channels", reserve_tracks=True, debug=plain,
                                     use_logical_buses=False, verbose=False)
        _, result = route_and_emit(graph, layout="channels", reserve_tracks=True, debug=ordered, verbose=False)
        tracks = [track for track in ordered["trace"]["schematic"]["tracks"]
                  if track["kind"] == "Logical Bus"]
        self.assertEqual(len(tracks), 4)
        self.assertTrue(all(track["actual"] for track in tracks))
        nets = {net["net"]: net["wires"]
                for net in _net_wires(ordered["logical_board"], ordered["nets"])}
        for track in tracks:
            axis = int(track["direction"] == "vertical")
            a, b = track["actual"]
            lane = a[1-axis]
            self.assertEqual(b[1-axis], lane)
            covered = set()
            for wire in nets[track["net"]]:
                for first, last in zip(wire["points"], wire["points"][1:]):
                    if first[1-axis] == last[1-axis] == lane:
                        covered.update(range(min(first[axis], last[axis]), max(first[axis], last[axis])))
            self.assertTrue(set(range(a[axis], b[axis])) <= covered)
        self.assertLessEqual(result["height"], baseline["height"])
        self.assertLessEqual(ordered["metrics"]["wire_length"], plain["metrics"]["wire_length"])
        self.assertLessEqual(ordered["metrics"]["wire_crossings"], plain["metrics"]["wire_crossings"])
