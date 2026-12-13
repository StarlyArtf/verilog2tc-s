import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_binary import parse_circuit_v16
from verilog2tc.tc_pin_placement import PlacementState
from verilog2tc.tc_channels import route_reserved
from verilog2tc.tc_floorplan import schematic_plan
from verilog2tc.tc_geometry import check_geometry, footprint
from verilog2tc.tc_hierarchical import export_hierarchy
from verilog2tc.tc_hierarchical_layout import Chip, Port, _shape, external_offset
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_layout_invariants import check_port_boundaries
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_validation import validate_layout
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import MazeRouter, build_tc_comps, route_and_emit
from verilog2tc.tc_topology import analyze_nets


class SchematicBoundaryTests(unittest.TestCase):
    def test_final_ports_are_ordered_outside_real_logic_footprints(self):
        graph = TCNetlist("ordered_ports")
        a = graph.cc_input(1, "operand[2]")
        b = graph.cc_input(1, "operand[0]")
        c = graph.cc_input(1, "operand[1]")
        graph.cc_output(graph.and1(a, b), 1, "q[1]")
        graph.cc_output(graph.or1(b, c), 1, "q[0]")
        data, _ = route_and_emit(graph, layout="channels", reserve_tracks=True, verbose=False)
        components = parse_circuit_bytes(data)["components"]
        shapes = [(n, footprint(n["kind"], n["pos"], n["rot"])) for n in components]
        internal_x = [x for n, f in shapes if not n["kind"].startswith("cc_")
                      for x, _ in (*f.body, *f.inputs, *f.outputs)]
        inputs = [(n, f) for n, f in shapes if n["kind"] == "cc_input"]
        outputs = [(n, f) for n, f in shapes if n["kind"] == "cc_output"]
        for n, shape in inputs:
            self.assertEqual(n["rot"], 0)
            self.assertLess(max(x for x, _ in (*shape.body, *shape.outputs)), min(internal_x))
        for n, shape in outputs:
            self.assertEqual(n["rot"], 0)
            self.assertGreater(min(x for x, _ in (*shape.body, *shape.inputs)), max(internal_x))
        self.assertEqual([n["user_label"] for n, _ in sorted(inputs, key=lambda pair: pair[0]["pos"][1])],
                         ["operand[0]", "operand[1]", "operand[2]"])
        self.assertEqual([n["user_label"] for n, _ in sorted(outputs, key=lambda pair: pair[0]["pos"][1])],
                         ["q[0]", "q[1]"])



    def test_shorter_internal_candidate_cannot_move_boundary_port(self):
        graph = TCNetlist()
        source = graph.cc_input(1, "a")
        gate = graph.not1(source)
        sink = graph.cc_output(gate, 1, "y")
        plan = schematic_plan(graph, recognize(graph), LayoutConfig())
        state = PlacementState(graph, plan=plan)
        x, y = plan.seeds[gate]
        self.assertFalse(state.can_place(source, (x-5, y), 0))
        self.assertFalse(state.can_place(sink, (x+5, y), 0))
        self.assertTrue(state.can_place(source, plan.ports[source], 0))
        self.assertTrue(state.can_place(sink, plan.ports[sink], 0))
        result = route_reserved(graph)
        for node in (source, sink):
            self.assertEqual(result.positions[node], plan.ports[node])

    def test_moving_skeleton_repositions_exported_trunk(self):
        graph = TCNetlist()
        source = graph.cc_input(4, "data")
        for i in range(4):
            word = graph.slice(source, i, 1)
            graph.cc_output(word, 1, f"y[{i}]")
        layouts = [route_reserved(graph, skeleton_displacement=dx) for dx in (0, 1)]
        used = [next(t for t in result.trace["tracks"] if t["net"] == source)
                for result in layouts]
        self.assertTrue(all(track["connected"] for track in used))
        self.assertNotEqual(used[0]["start"], used[1]["start"])
        self.assertNotEqual(layouts[0].wires, layouts[1].wires)
        for result, track in zip(layouts, used, strict=True):
            x = track["start"][0]
            self.assertTrue(any(a[0] == x == b[0] and a[1] != b[1]
                                for wire in result.wires
                                for a, b in zip(wire["points"], wire["points"][1:])))

    def test_carry_refinement_preserves_boundary_and_readback_lvs(self):
        graph = TCNetlist()
        a, b = (graph.cc_input(3, port) for port in ("a", "b"))
        carry = graph.cc_input(1, "carry_in")
        sums = []
        for i in range(3):
            x, y = graph.slice(a, i, 1), graph.slice(b, i, 1)
            p = graph.xor1(x, y)
            sums.append(graph.xor1(p, carry))
            carry = graph.or1(graph.and1(x, y), graph.and1(p, carry))
        graph.cc_output(graph.concat_many(sums), 3, "sum")
        graph.cc_output(carry, 1, "carry")
        debug = {}
        raw, _ = route_and_emit(graph, layout="channels", reserve_tracks=True, verbose=False, debug=debug)
        board = parse_circuit_bytes(raw)
        geometry = validate_layout(graph, board)
        trace = debug["trace"]["schematic"]
        check_port_boundaries(board["components"], geometry.footprints,
                              gaps=(trace["input_gap"], trace["output_gap"]))

    def test_foundry_boundary_and_parent_pin_offsets_from_binary(self):
        def ports():
            return {"a": {"direction": "input", "bits": [2]},
                    "y": {"direction": "output", "bits": [3]}}

        design = {"modules": {
            "leaf": {"ports": ports(), "cells": {
                "inv": {"type": "$not", "connections": {"A": [2], "Y": [3]}},
            }},
            "top": {"ports": ports(), "cells": {
                "child": {"type": "leaf", "connections": {"a": [2], "y": [3]}},
            }},
        }}
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            export = export_hierarchy(design, "top", root, "boundaries",
                                      top_kind="foundry", layout_mode="channels")
            manifest = json.loads((root / "hierarchy.json").read_text())
            leaf = parse_circuit_v16(str(export.definitions["leaf"]))
            parent = parse_circuit_v16(str(export.top_path))
            items = manifest["definitions"]["leaf"]["ports"]
            offsets = {c["user_label"]: external_offset(c["pos"]) for c in leaf["components"]
                       if c["kind"].startswith("cc_")}
            self.assertEqual({p["name"]: tuple(p["offset"]) for p in items}, offsets)
            chip = Chip(leaf["custom_id"], tuple(Port(**p) for p in items))
            shapes = [_shape(c, {chip.id: chip}) for c in parent["components"]]
            physical = next(c for c in parent["components"] if c["kind"] == "custom")
            x, y = physical["pos"]
            geometry = check_geometry(parent["components"], parent["wires"], shapes=shapes)
            endpoints = {p for net in geometry.nets for p in net["endpoints"]}
            self.assertTrue({(x+dx, y+dy) for dx, dy in offsets.values()} <= endpoints)
            check_port_boundaries(parent["components"], shapes)
            check_port_boundaries(leaf["components"], check_geometry(
                leaf["components"], leaf["wires"]).footprints)


    def test_routing_refinement_removes_crossings_without_moving_components(self):
        graph = TCNetlist()
        a, b = (graph.cc_input(1, label) for label in ("a", "b"))
        y, z = (graph.cc_output(n, 1, label) for n, label in ((a, "y"), (b, "z")))
        positions = {a: (0, 0), b: (0, 16), y: (36, 0), z: (36, 16)}
        components = build_tc_comps(graph, positions)
        router = MazeRouter(graph, positions, nets=analyze_nets(graph))
        router._commit_vertices(a, [(3, 0), (9, 0), (9, 20), (28, 20), (28, 0), (33, 0)])
        router._commit_vertices(b, [(3, 16), (33, 16)])
        before = validate_layout(graph, {"components": components, "wires": router.export_wires()})
        self.assertEqual(before.crossings, 2)
        router.refine_schematic_routes(passes=1)
        after = validate_layout(graph, {"components": components, "wires": router.export_wires()})
        self.assertEqual(after.crossings, 0)
        self.assertEqual(router.positions, positions)
