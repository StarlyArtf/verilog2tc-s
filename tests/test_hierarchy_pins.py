import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from verilog2tc.cli import main
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_hierarchical import export_auto_hierarchy, export_hierarchy
from verilog2tc.tc_hierarchy_pins import HierarchyPins
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_pin_map import pin_map


def pin(x, y, side, direction="input"):
    return dict(direction=direction, bits=1, slot=[x, y], mode="fixed", side=side)


def design():
    ports = {"a": {"direction": "input", "bits": [2]},
             "y": {"direction": "output", "bits": [3]}}
    modules = {}
    for name, kind in (("leaf", "$not"), ("middle", "leaf"), ("top", "middle")):
        links = {"A": [2], "Y": [3]} if kind == "$not" else {"a": [2], "y": [3]}
        modules[name] = {"ports": ports, "cells": {
            "inner": {"type": kind, "parameters": {}, "connections": links}}}
    return {"modules": modules}


class HierarchyPinTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.top = {"a": pin(-6, -1, "left"), "y": pin(6, 1, "right", "output")}
        self.middle = {"a": pin(0, -4, "top"), "y": pin(0, 4, "bottom", "output")}
        self.leaf = {"a": pin(3, 0, "right"), "y": pin(-3, 0, "left", "output")}

    def test_child_ids_track_interface_and_propagate_to_parents(self):
        ids = []
        for tag, mode, span in (("small", "pcl", 3), ("large", "pcl-ex", 5),
                                ("repeat", "pcl", 3)):
            leaf = {"a": pin(span, 0, "right"), "y": pin(-span, 0, "left", "output")}
            policy = HierarchyPins(self.top, {"middle": self.middle, "leaf": leaf})
            result = export_hierarchy(design(), "top", self.root/tag, "pkg",
                                      layout_mode=mode, pins=policy)
            boards = {key: parse_circuit_bytes(path.read_bytes(), legacy_fallback=False)
                      for key, path in {**result.definitions, "top": result.top_path}.items()}
            for parent, child in (("top", "middle"), ("middle", "leaf")):
                board = boards[parent]
                instance, = [c for c in board["components"] if c["kind"] == "custom"]
                self.assertEqual(board["dependencies"], [boards[child]["custom_id"]])
                self.assertEqual(instance["custom_id"], boards[child]["custom_id"])
                x, y = instance["pos"]
                ends = {w[k] for w in board["wires"] for k in ("start", "end")}
                for spec in policy.modules[child].values():
                    dx, dy = spec["slot"]
                    self.assertIn((x + dx, y + dy), ends)
            ids.append(tuple(boards[k]["custom_id"] for k in ("leaf", "middle", "top")))
        self.assertEqual(ids[0], ids[2])
        self.assertNotEqual(ids[0][0], ids[1][0])
        self.assertNotEqual(ids[0][1], ids[1][1])
        self.assertEqual(ids[0][2], ids[1][2])

    def test_nested_public_slots_and_four_faces(self):
        for mode in ("pcl", "topology", "pcl-ex"):
            with self.subTest(layout=mode):
                policy = HierarchyPins(self.top, {"middle": self.middle, "leaf": self.leaf})
                result = export_hierarchy(design(), "top", self.root/mode, "pkg",
                                          layout_mode=mode, pins=policy)
                for path, specs in [(result.top_path, self.top),
                                    (result.definitions["middle"], self.middle),
                                    (result.definitions["leaf"], self.leaf)]:
                    actual = pin_map(path.read_bytes())
                    self.assertEqual(set(actual), set(specs))
                    for name in actual:
                        self.assertEqual(actual[name]["slot"], specs[name]["slot"])
                self.assertEqual(result.graph.step({"a": 1}, {})[0], {"y": 0})
                self.assertEqual(result.pin_maps, dict(top=self.top, modules=policy.modules))

    def test_cli_bundle_round_trip_with_data_source(self):
        first = export_hierarchy(design(), "top", self.root/"first", "pkg", layout_mode="pcl")
        source = self.root/"top.json"
        source.write_text(json.dumps(self.top))
        out = self.root/"new"
        with patch("verilog2tc.cli.run_yosys_to_json", side_effect=lambda *a, **kw: (design(), "top")):
            self.assertEqual(main(["in.v", "-t", "top", "--hierarchy", "preserve", "-l", "pcl",
                                   "--pins", str(source), "--module-pins",
                                   "leaf=" + str(first.definitions["leaf"]), "--pin-mode", "fixed",
                                   "--export-pins", str(out/"bundle.json"), "-o", str(out), "-q"]), 0)
        bundle = HierarchyPins.load(out/"bundle.json", [], mode="fixed")
        self.assertEqual(set(bundle.modules), {"middle", "leaf"})
        self.assertEqual(bundle.top, self.top)
        self.assertTrue(all(s["mode"] == "fixed" for s in bundle.modules["leaf"].values()))
        again = export_hierarchy(design(), "top", self.root/"again", "pkg", layout_mode="pcl", pins=bundle)
        self.assertEqual(pin_map(again.top_path.read_bytes()),
                         pin_map((out/json.loads((out/"hierarchy.json").read_text())["top_file"]).read_bytes()))

    def test_partial_only_fills_public_ports(self):
        policy = HierarchyPins({"a": self.top["a"]}, policy="partial")
        result = export_hierarchy(design(), "top", self.root/"part", "pkg", pins=policy)
        self.assertEqual(set(result.pin_maps["top"]), {"a", "y"})
        self.assertEqual(result.pin_maps["top"]["a"], self.top["a"])
        self.assertNotIn("__tc_hier_", json.dumps(result.pin_maps))

    def test_architecture_child_only_and_reject_unknown(self):
        result = export_hierarchy(design(), "top", self.root/"board", "pkg", top_kind="architecture",
                                  pins=HierarchyPins(modules={"middle": self.middle}))
        self.assertNotIn("top", result.pin_maps)
        self.assertEqual(result.pin_maps["modules"]["middle"], self.middle)
        with self.assertRaisesRegex(ValueError, "Architecture tops"):
            export_hierarchy(design(), "top", self.root/"bad", "pkg", top_kind="architecture",
                             pins=HierarchyPins(self.top))
        for policy, reason in ((HierarchyPins(modules={"typo": self.leaf}), "Unknown child"),
                               (HierarchyPins({"a": self.top["a"]}), "missing"),
                               (HierarchyPins({"__tc_hier_2": self.top["a"]}, policy="partial"), "unknown")):
            with self.assertRaisesRegex(ValueError, reason):
                export_hierarchy(design(), "top", self.root/"bad", "pkg", pins=policy)
            self.assertFalse((self.root/"bad").exists())

    def test_blocked_parent_cannot_fall_back_to_unlocked_placement(self):
        blocked = {"a": pin(-3, 0, "left"), "y": pin(-4, 0, "left", "output")}
        with self.assertRaisesRegex(ValueError, "blocked"):
            export_hierarchy(design(), "top", self.root/"bad", "pkg", pins=HierarchyPins(blocked))
        self.assertFalse((self.root/"bad").exists())

    def test_auto_direction_and_fixed_reimport(self):
        graph = TCNetlist("top")
        for name in "ab":
            node = graph.cc_input(1, name)
            for _ in range(18):
                node = graph.not1(node)
            graph.cc_output(node, 1, "y"+name)
        for mode in ("pcl", "pcl-ex"):
            with self.subTest(layout=mode):
                def build(tag, pins):
                    return export_auto_hierarchy(graph, set(), self.root/tag, "pkg", LayoutConfig(effort="fast"),
                                                 top_kind="foundry", layout_mode=mode, pins=pins)
                first = build(mode, None)
                child = first.pin_maps["modules"]["folded_001"]
                self.assertTrue(all(p["mode"] == "auto" for p in child.values()))
                self.assertGreaterEqual(len({p["side"] for p in child.values()}), 2)
                second = build(mode+"2", HierarchyPins(**first.pin_maps, mode="fixed"))
                for name, path in first.definitions.items():
                    self.assertEqual(pin_map(path.read_bytes()), pin_map(second.definitions[name].read_bytes()))
                self.assertEqual(pin_map(first.top_path.read_bytes()), pin_map(second.top_path.read_bytes()))

    @patch("verilog2tc.tc_auto_hierarchy._MAX_NODES", 16)
    def test_shared_definition_has_one_interface(self):
        graph = TCNetlist("top")
        n = graph.cc_input(1, "a")
        for _ in range(32):
            n = graph.not1(n)
        graph.cc_output(n, 1, "y")
        result = export_auto_hierarchy(graph, set(), self.root/"share", "pkg", LayoutConfig(effort="fast"),
                                       top_kind="foundry")
        manifest = json.loads((self.root/"share"/"hierarchy.json").read_text())
        self.assertEqual(len(result.definitions), 1)
        self.assertEqual(len(manifest["instances"]["top"]), 2)
        self.assertEqual({i["module"] for i in manifest["instances"]["top"]}, {"folded_001"})
        self.assertEqual(manifest["definitions"]["folded_001"]["layout"]["pin_source"], "parent")
