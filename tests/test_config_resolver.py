import json
import tempfile
import unittest
from pathlib import Path

from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_layout_config import LayoutConfig


class ConfigResolverTests(unittest.TestCase):
    def _write(self, root, value):
        path = Path(root) / "layout.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def test_legacy_config_splits_component_spacing_by_consumer(self):
        legacy = {
            "layout": {
                "style": "compact",
                "component_spacing": 7,
                "pin_clearance": 2,
                "placement_iterations": 5,
            },
            "routing": {
                "wire_spacing": 2,
                "search_budget": 9000,
            },
        }
        with tempfile.TemporaryDirectory() as root:
            resolved = ConfigResolver.resolve(
                mode="topology", json_path=self._write(root, legacy)
            )

        self.assertEqual(resolved.config.objective, "compact")
        self.assertEqual(resolved.config.organization, "flat")
        self.assertEqual(resolved.config.geometry.preferred_component_gap, 7)
        self.assertEqual(resolved.config.placement.local_search_radius, 30)
        self.assertEqual(resolved.config.optimization.local_refinement_iterations, 5)
        self.assertEqual(resolved.config.optimization.routing_search_budget, 9000)
        self.assertEqual(resolved.config.geometry.wire_clearance, 2)
        self.assertFalse(resolved.config.geometry.adaptive_space)
        self.assertEqual(
            resolved.sources["geometry.preferred_component_gap"],
            "json:legacy.layout.component_spacing",
        )
        self.assertTrue(any(
            entry["legacy"] == "layout.component_spacing"
            and "placement.local_search_radius" in entry["mapped_to"]
            for entry in resolved.migration
        ))

    def test_new_schema_round_trips_all_five_domains(self):
        document = {
            "schema_version": 2,
            "objective": "balanced",
            "organization": "adaptive",
            "signal_organization": "backbone_driven",
            "effort": "fast",
            "geometry": {
                "minimum_component_gap": 0,
                "preferred_component_gap": 6,
                "wire_clearance": 2,
            },
            "placement": {
                "local_search_radius": 17,
                "candidate_limit": 21,
            },
            "topology": {
                "consumer_similarity_threshold": 0.6,
                "skeleton_strategy": "backbone_driven",
                "flat_leaf_component_limit": 72,
            },
            "hierarchy": {
                "macro_variant_limit": 3,
            },
            "optimization": {
                "layout_feedback_iterations": 2,
                "topology_expansion_budget": 6400,
                "phase_time_budgets_seconds": {
                    "placement": 1.5,
                },
            },
        }
        with tempfile.TemporaryDirectory() as root:
            resolved = ConfigResolver.resolve(
                mode="topology", json_path=self._write(root, document)
            )

        self.assertEqual(resolved.config.geometry.preferred_component_gap, 6)
        self.assertEqual(resolved.config.placement.local_search_radius, 17)
        self.assertEqual(resolved.config.topology.consumer_similarity_threshold, 0.6)
        self.assertEqual(resolved.config.topology.flat_leaf_component_limit, 72)
        self.assertEqual(resolved.config.hierarchy.macro_variant_limit, 3)
        self.assertEqual(resolved.config.optimization.topology_expansion_budget, 6400)
        self.assertEqual(
            resolved.config.optimization.phase_time_budgets_seconds["placement"], 1.5
        )
        self.assertEqual(
            resolved.sources["placement.local_search_radius"], "json:placement.local_search_radius"
        )

    def test_cli_override_wins_after_effort_and_json(self):
        document = {
            "schema_version": 2,
            "objective": "compact",
            "placement": {"local_search_radius": 40},
        }
        with tempfile.TemporaryDirectory() as root:
            resolved = ConfigResolver.resolve(
                mode="topology",
                json_path=self._write(root, document),
                cli_overrides={"objective": "readable", "effort": "thorough"},
            )

        self.assertEqual(resolved.config.objective, "readable")
        self.assertEqual(resolved.sources["objective"], "cli:objective")
        self.assertEqual(resolved.sources["effort"], "cli:effort")
        self.assertEqual(resolved.config.placement.local_search_radius, 40)
        self.assertEqual(resolved.config.optimization.topology_expansion_budget, 24000)

    def test_explicit_new_cli_intent_overrides_legacy_layout_style(self):
        resolved = ConfigResolver.resolve(
            mode="topology",
            cli_overrides={
                "layout_style": "hierarchical",
                "objective": "compact",
                "organization": "adaptive",
            },
        )

        self.assertEqual(resolved.config.objective, "compact")
        self.assertEqual(resolved.config.organization, "adaptive")
        self.assertEqual(resolved.sources["objective"], "cli:objective")
        self.assertEqual(resolved.sources["organization"], "cli:organization")

    def test_effort_changes_budgets_without_changing_geometry(self):
        fast = ConfigResolver.resolve(mode="topology", cli_overrides={"effort": "fast"})
        thorough = ConfigResolver.resolve(
            mode="topology", cli_overrides={"effort": "thorough"}
        )

        self.assertEqual(
            fast.config.geometry.preferred_component_gap,
            thorough.config.geometry.preferred_component_gap,
        )
        self.assertLess(
            fast.config.optimization.topology_expansion_budget,
            thorough.config.optimization.topology_expansion_budget,
        )

    def test_topology_defaults_enable_adaptive_spacing_without_legacy_migration(self):
        resolved = ConfigResolver.resolve(mode="topology")

        self.assertTrue(resolved.config.geometry.adaptive_space)
        self.assertEqual(resolved.migration, ())

    def test_public_api_contract_distinguishes_direct_and_resolved_topology_defaults(self):
        direct = LayoutConfig()
        resolved = ConfigResolver.resolve(mode="topology").config

        self.assertFalse(direct.geometry.adaptive_space)
        self.assertTrue(resolved.geometry.adaptive_space)
        self.assertIsNot(direct.geometry, resolved.geometry)

    def test_unknown_new_field_fails_before_layout(self):
        document = {
            "schema_version": 2,
            "geometry": {"component_spacing": 4},
        }
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(ValueError, "unknown geometry field"):
                ConfigResolver.resolve(
                    mode="topology", json_path=self._write(root, document)
                )

    def test_legacy_and_new_schemas_cannot_be_mixed(self):
        document = {
            "schema_version": 2,
            "layout": {"component_spacing": 4},
        }
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(ValueError, "cannot mix"):
                ConfigResolver.resolve(
                    mode="semantic", json_path=self._write(root, document)
                )

    def test_debug_lists_explicit_fields_not_used_by_selected_mode(self):
        document = {
            "schema_version": 2,
            "topology": {"consumer_similarity_threshold": 0.65},
            "geometry": {"preferred_component_gap": 3},
        }
        with tempfile.TemporaryDirectory() as root:
            resolved = ConfigResolver.resolve(
                mode="semantic", json_path=self._write(root, document)
            )
        resolved.usage.mark("geometry.preferred_component_gap")
        debug = resolved.debug_dict(layout_mode="semantic")

        self.assertIn("topology.consumer_similarity_threshold", debug["unused"])
        self.assertNotIn("geometry.preferred_component_gap", debug["unused"])


if __name__ == "__main__":
    unittest.main()
