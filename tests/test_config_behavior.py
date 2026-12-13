import unittest
from dataclasses import replace

from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_constructive import construct_layout
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_layout_metrics import placement_cost
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_topology_layout import layout_topology


def chain_graph():
    graph = TCNetlist("config_chain")
    value = graph.cc_input(1, "a")
    for _ in range(7):
        value = graph.not1(value)
    graph.cc_output(value, 1, "y")
    return graph


class ConfigBehaviorTests(unittest.TestCase):
    @staticmethod
    def metrics(area=1000, crossings=2, length=200, bends=4):
        return {
            "wire_crossings": crossings,
            "wire_bends": bends,
            "wire_length": length,
            "area": area,
            "reverse_flow_length": 0,
            "pin_alignment": 0.8,
            "component_alignment": 0.8,
            "channel_utilization": 0.2,
            "module_bounds": {},
        }

    def test_constructive_effort_controls_beam_and_expansion_budget(self):
        resolved = ConfigResolver.resolve(
            mode="constructive", cli_overrides={"effort": "thorough"}
        )
        result = construct_layout(chain_graph(), resolved.config)

        self.assertEqual(result.trace["beam_width"], 6)
        self.assertEqual(result.trace["expansion_limit"], 40000)
        self.assertEqual(result.trace["frontier_choice_limit"], 4)
        self.assertEqual(result.trace["candidate_limit"], 48)

    def test_topology_flat_limit_switches_large_leaf_to_structured_fallback(self):
        config = LayoutConfig()
        config = replace(
            config,
            topology=replace(config.topology, flat_leaf_component_limit=4),
        )
        result = layout_topology(chain_graph(), config, max_expansions=2000)

        self.assertTrue(result.trace["used_semantic_floorplan"])
        self.assertEqual(
            result.trace["region_strategies"]["flexible_logic"],
            "structural_only",
        )

    def test_topology_phase_budget_fails_with_explicit_traceable_error(self):
        config = LayoutConfig()
        config = replace(
            config,
            optimization=replace(
                config.optimization,
                phase_time_budgets_seconds=replace(
                    config.optimization.phase_time_budgets_seconds,
                    placement=1e-12,
                ),
            ),
        )
        with self.assertRaisesRegex(RuntimeError, "placement time budget"):
            layout_topology(chain_graph(), config, max_expansions=4000)

    def test_balanced_objective_is_distinct_from_readable_and_compact(self):
        base = self.metrics(area=1000)
        larger = self.metrics(area=2000)
        readable_delta = (
            placement_cost(larger, "readable", 10)
            - placement_cost(base, "readable", 10)
        )
        balanced_delta = (
            placement_cost(larger, "balanced", 10)
            - placement_cost(base, "balanced", 10)
        )
        compact_delta = (
            placement_cost(larger, "compact", 10)
            - placement_cost(base, "compact", 10)
        )

        self.assertNotEqual(balanced_delta, readable_delta)
        self.assertLess(readable_delta, balanced_delta)
        self.assertLess(balanced_delta, compact_delta)

    def test_topology_only_options_do_not_change_semantic_output(self):
        base = LayoutConfig()
        changed = replace(
            base,
            topology=replace(
                base.topology,
                consumer_similarity_threshold=0.4,
                skeleton_strategy="component_driven",
                skeleton_pitch=24,
            ),
        )
        first, _ = route_and_emit(
            chain_graph(), layout="semantic", config=base, verbose=False,
        )
        second, _ = route_and_emit(
            chain_graph(), layout="semantic", config=changed, verbose=False,
        )

        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
