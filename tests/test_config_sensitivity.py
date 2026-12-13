import unittest

from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_config_sensitivity import build_sensitivity_variants


class ConfigSensitivityTests(unittest.TestCase):
    def test_each_sensitivity_variant_changes_one_semantic_control(self):
        base = ConfigResolver.resolve(mode="topology").config
        variants = build_sensitivity_variants(base)

        self.assertEqual(set(variants), {
            "component_gap_1",
            "component_gap_8",
            "search_radius_8",
            "search_radius_32",
            "skeleton_component_driven",
            "skeleton_backbone_driven",
            "feedback_1",
            "feedback_5",
            "refinement_1",
            "refinement_5",
        })
        for name, config in variants.items():
            with self.subTest(name=name):
                self.assertEqual(len(_changed_paths(base, config)), 1)


def _changed_paths(left, right):
    changed = set()

    def walk(a, b, prefix):
        if type(a) is not type(b):
            changed.add(prefix)
            return
        if hasattr(a, "__dataclass_fields__"):
            for name in a.__dataclass_fields__:
                walk(getattr(a, name), getattr(b, name), f"{prefix}.{name}".strip("."))
        elif isinstance(a, dict):
            for key in set(a) | set(b):
                walk(a.get(key), b.get(key), f"{prefix}.{key}".strip("."))
        elif a != b:
            changed.add(prefix)

    walk(left, right, "")
    return changed


if __name__ == "__main__":
    unittest.main()
