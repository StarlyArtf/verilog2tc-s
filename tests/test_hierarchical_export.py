import unittest
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from verilog2tc.tc_binary import parse_circuit_v16
from verilog2tc.tc_hierarchical import export_hierarchy
from verilog2tc.tc_hierarchical_layout import _has_combinational_cycle, _shape


def port(direction, bits):
    return {"direction": direction, "bits": bits}


class HierarchicalExportTests(unittest.TestCase):
    def test_native_combinational_cycle_is_rejected(self):
        components = [
            {"kind": "not_bit", "pos": (0, 0), "rot": 0},
            {"kind": "not_bit", "pos": (10, 0), "rot": 0},
        ]
        shapes = [_shape(component, {}) for component in components]
        wires = [
            {"start": shapes[0].output, "end": shapes[1].inputs[0],
             "points": [shapes[0].output, shapes[1].inputs[0]]},
            {"start": shapes[1].output, "end": shapes[0].inputs[0],
             "points": [shapes[1].output, shapes[0].inputs[0]]},
        ]
        self.assertTrue(
            _has_combinational_cycle(components, shapes, wires)
        )

    def test_auto_hierarchy_uses_macro_aware_bridge_candidates(self):
        design = {"modules": {
            "leaf": {
                "ports": {"a": port("input", [2]), "y": port("output", [3])},
                "cells": {"inv": {"type": "$not", "parameters": {},
                                  "connections": {"A": [2], "Y": [3]}}},
            },
            "top": {
                "ports": {
                    "a": port("input", [2]), "b": port("input", [4]),
                    "x": port("output", [3]), "y": port("output", [5]),
                },
                "cells": {
                    "local": {"type": "$not", "parameters": {},
                              "connections": {"A": [2], "Y": [6]}},
                    "left": {"type": "leaf", "connections": {"a": [4], "y": [3]}},
                    "right": {"type": "leaf", "connections": {"a": [6], "y": [5]}},
                },
            },
        }}
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            export_hierarchy(
                design, "top", root, "macro-aware",
                layout_mode="auto", top_kind="architecture",
            )
            manifest = json.loads((root/"hierarchy.json").read_text(encoding="utf-8"))
            bridge = manifest["top_layout"]["bridge"]
            self.assertIsNotNone(bridge["selected"])
            self.assertGreaterEqual(len(bridge["plans"]), 3)
            self.assertTrue(bridge["candidates"])
            self.assertTrue(any(candidate["fully_routed"]
                                for candidate in bridge["plans"]))
            selected = next(
                item for item in bridge["candidates"]
                if item["name"] == bridge["selected"]
            )
            self.assertEqual(len(selected["custom_positions"]), 2)
            self.assertGreaterEqual(len(set(
                tuple(point) for point in selected["custom_positions"].values()
            )), 1)

    def test_hierarchy_can_use_auto_layout_for_every_module(self):
        design = {"modules": {
            "leaf": {
                "ports": {"a": port("input", [2]), "y": port("output", [3])},
                "cells": {"inv": {"type": "$not", "parameters": {},
                                  "connections": {"A": [2], "Y": [3]}}},
            },
            "top": {
                "ports": {"a": port("input", [2]), "y": port("output", [3])},
                "cells": {"inner": {"type": "leaf", "connections": {"a": [2], "y": [3]}}},
            },
        }}
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            export_hierarchy(design, "top", root, "auto-check",
                             layout_mode="auto")
            manifest = json.loads((root / "hierarchy.json").read_text(encoding="utf-8"))
            self.assertNotEqual(manifest["top_layout"]["layout"], "")
            self.assertNotEqual(manifest["definitions"]["leaf"]["layout"]["layout"], "")

    def test_hierarchy_can_use_channels_layout_for_every_module(self):
        design = {"modules": {
            "leaf": {
                "ports": {"a": port("input", [2]), "y": port("output", [3])},
                "cells": {"inv": {"type": "$not", "parameters": {},
                                  "connections": {"A": [2], "Y": [3]}}},
            },
            "top": {
                "ports": {"a": port("input", [2]), "y": port("output", [3])},
                "cells": {"inner": {"type": "leaf", "connections": {"a": [2], "y": [3]}}},
            },
        }}
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            export_hierarchy(design, "top", root, "channels-check",
                             layout_mode="channels")
            manifest = json.loads((root / "hierarchy.json").read_text(encoding="utf-8"))
            self.assertTrue(manifest["top_layout"]["layout"].startswith(("balanced-", "layered-", "regional-", "channels", "structured-")))
            self.assertTrue(manifest["definitions"]["leaf"]["layout"]["layout"]
                            .startswith(("balanced-", "layered-", "regional-", "channels", "structured-")))

    def test_each_hierarchy_artifact_records_auto_layout(self):
        design = {"modules": {
            "leaf": {
                "ports": {"a": port("input", [2]), "y": port("output", [3])},
                "cells": {"inv": {"type": "$not", "parameters": {},
                                  "connections": {"A": [2], "Y": [3]}}},
            },
            "top": {
                "ports": {"a": port("input", [2]), "y": port("output", [3])},
                "cells": {"inner": {"type": "leaf", "connections": {"a": [2], "y": [3]}}},
            },
        }}
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            result = export_hierarchy(design, "top", root, "semantic-check",
                                      top_kind="architecture")
            manifest = json.loads((root / "hierarchy.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["top_file"], "schematics/architecture/verilog2tc/semantic-check/circuit.data")
            self.assertEqual(manifest["architecture"], manifest["top_file"])
            self.assertEqual(root / manifest["top_file"], result.architecture)
            self.assertEqual(manifest["definitions"]["leaf"]["file"],
                             "schematics/foundry/verilog2tc/semantic-check/leaf/circuit.data")
            self.assertEqual(root / manifest["definitions"]["leaf"]["file"], result.definitions["leaf"])
            self.assertTrue(manifest["top_layout"]["layout"].startswith(("topology-", "balanced-", "regional-", "maze", "pcl-")))
            self.assertTrue(manifest["definitions"]["leaf"]["layout"]["layout"]
                            .startswith(("topology-", "balanced-", "regional-", "maze", "pcl-")))

    def test_foundry_top_is_default_and_keeps_child_and_public_pins(self):
        design = {"modules": {
            "leaf": {
                "ports": {"a": port("input", [2]), "y": port("output", [3])},
                "cells": {"inv": {"type": "$not", "parameters": {},
                                  "connections": {"A": [2], "Y": [3]}}},
            },
            "top": {
                "ports": {"a": port("input", [2]), "y": port("output", [3])},
                "cells": {"inner": {"type": "leaf", "connections": {"a": [2], "y": [3]}}},
            },
        }}
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            result = export_hierarchy(design, "top", root, "wrapped")
            self.assertEqual(result.top_path, root/"schematics/foundry/verilog2tc/wrapped/top/circuit.data")
            manifest = json.loads((root / "hierarchy.json").read_text(encoding="utf-8"))
            self.assertEqual(root / manifest["top_file"], result.top_path)
            self.assertEqual(root / manifest["definitions"]["leaf"]["file"], result.definitions["leaf"])
            self.assertEqual(result.definitions["leaf"].parent.parent, result.top_path.parent.parent)
            self.assertIsNone(result.architecture)
            board = parse_circuit_v16(str(result.top_path))
            child = parse_circuit_v16(str(result.definitions["leaf"]))
            self.assertNotEqual(board["custom_id"], 0)
            self.assertNotEqual(board["custom_id"], child["custom_id"])
            self.assertEqual(board["dependencies"], [child["custom_id"]])
            self.assertCountEqual([c["kind"] for c in board["components"]],
                                  ["custom", "cc_input", "cc_output"])
            self.assertEqual(result.graph.step({"a": 1}, {})[0], {"y": 0})

    def test_reuses_a_definition_with_two_outputs(self):
        design = {"modules": {
            "leaf": {
                "ports": {"a": port("input", [2]), "first": port("output", [2]),
                          "second": port("output", [3])},
                "cells": {"inv": {"type": "$not", "parameters": {},
                                  "connections": {"A": [2], "Y": [3]}}},
            },
            "top": {
                "ports": {"a": port("input", [2]), "b": port("input", [3]),
                          "x": port("output", [4]), "y": port("output", [5])},
                "cells": {
                    "left": {"type": "leaf", "connections": {"a": [2], "first": [4], "second": [6]}},
                    "right": {"type": "leaf", "connections": {"a": [3], "first": [7], "second": [5]}},
                },
            },
        }}
        with TemporaryDirectory() as scratch:
            result = export_hierarchy(design, "top", Path(scratch), "reuse",
                                      top_kind="architecture")
            self.assertEqual(len(result.definitions), 1)
            board = parse_circuit_v16(str(result.architecture))
            instances = [c for c in board["components"] if c["kind"] == "custom"]
            self.assertEqual([c["user_label"] for c in instances], ["left", "right"])
            self.assertEqual(len({c["custom_id"] for c in instances}), 1)
            outputs, _, _ = result.graph.step({"a": 1, "b": 1}, {})
            self.assertEqual(outputs, {"x": 1, "y": 0})
