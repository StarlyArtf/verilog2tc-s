import unittest
from unittest.mock import patch
from types import SimpleNamespace

from tools.benchmark_topology_builtins import register_bank
from verilog2tc.tc_hierarchy_regions import (
    HierarchyLayoutCache,
    hierarchy_floorplan,
    hierarchy_parent_strategies,
    hierarchy_scope_report,
)
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_physical_macro import build_macro_tree
from verilog2tc.tc_route import build_tc_comps
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tc_channels import route_channels
from verilog2tc.tc_layout_invariants import check_invariants, mandatory_failures
from verilog2tc.tc_validation import validate_layout


def hierarchy_graph():
    graph = TCNetlist("hierarchy_regions")
    for module, input_name in (("alu", "a"), ("regfile", "b")):
        for lane in range(2):
            source = graph.cc_input(1, f"{input_name}{lane}")
            value = graph.not1(source)
            output = graph.cc_output(value, 1, f"{module}_{lane}")
            path = (module, f"lane{lane}")
            for node in (source, value, output):
                graph.instance_paths[node] = path
    return graph


def parameterized_module_graph():
    graph = TCNetlist("parameterized_modules")
    for module, value in (("left", 1), ("right", 2)):
        constant = graph.const(value, 8)
        output = graph.cc_output(constant, 8, module)
        for node in (constant, output):
            graph.instance_paths[node] = (module,)
    return graph


class HierarchyRegionTests(unittest.TestCase):
    def test_nested_instance_paths_form_deterministic_scopes(self):
        graph = hierarchy_graph()
        report = hierarchy_scope_report(graph)
        scopes = {tuple(item["scope"]): item for item in report}
        self.assertEqual(set(scopes), {
            ("alu",), ("regfile",), ("alu", "lane0"), ("alu", "lane1"),
            ("regfile", "lane0"), ("regfile", "lane1"),
        })
        self.assertEqual(scopes[("alu",)]["member_count"], 6)
        self.assertTrue(set(scopes[("alu", "lane0")]["members"])
                        <= set(scopes[("alu",)]["members"]))

    def test_hierarchy_floorplan_places_every_node_and_keeps_scope_boxes(self):
        graph = hierarchy_graph()
        recognition = recognize(graph, analyze_nets(graph))
        plan = hierarchy_floorplan(graph, recognition, LayoutConfig())
        self.assertIsNotNone(plan)
        self.assertEqual(set(plan.slots), set(range(len(graph.nodes))))
        groups = [guide for guide in plan.guides if guide["kind"] == "hierarchy_macro"]
        top = {(tuple(guide["scope"])): guide for guide in groups if guide["depth"] == 1}
        self.assertEqual(set(top), {("alu",), ("regfile",)})
        scopes = [tuple(guide["scope"]) for guide in groups]
        self.assertEqual(len(scopes), len(set(scopes)))
        self.assertEqual(top[("alu",)]["members"], tuple(range(6)))
        self.assertEqual(top[("regfile",)]["members"], tuple(range(6, 12)))
        root = next(guide for guide in plan.guides if guide["kind"] == "hierarchy_root")
        self.assertEqual(root["free_boxes"], 0)

        positions, wires = route_channels(
            graph, floorplan=plan, config=LayoutConfig(),
            net_info=analyze_nets(graph),
        )
        board = {
            "components": build_tc_comps(graph, positions),
            "wires": wires,
        }
        validate_layout(graph, board)

    def test_macro_tree_recursively_composes_module_boxes(self):
        graph = hierarchy_graph()
        recognition = recognize(graph, analyze_nets(graph))
        tree = build_macro_tree(graph, recognition, depth=2)
        scopes = []

        def visit(macro):
            if macro.kind == "hierarchy_region":
                scopes.append(macro)
            for child in macro.children:
                visit(child)

        visit(tree)
        names = {macro.id for macro in scopes}
        self.assertIn("hierarchy:alu", names)
        self.assertIn("hierarchy:regfile", names)
        self.assertTrue(all("module_boundary" in macro.evidence for macro in scopes))
        all_leaves = [node for macro in scopes if macro.id == "hierarchy:alu"
                      for node in macro.leaves]
        self.assertEqual(sorted(all_leaves), list(range(6)))

    def test_identical_modules_use_independent_layout_and_reuse_template(self):
        graph = hierarchy_graph()
        recognition = recognize(graph, analyze_nets(graph))
        plan = hierarchy_floorplan(graph, recognition, LayoutConfig())
        groups = {
            tuple(guide["scope"]): guide
            for guide in plan.guides if guide["kind"] == "hierarchy_macro"
            and guide["depth"] == 1
        }
        alu = groups[("alu",)]
        regfile = groups[("regfile",)]
        self.assertEqual(alu["layout"], "independent")
        self.assertEqual(regfile["layout"], "independent")
        self.assertEqual(alu["template_signature"], regfile["template_signature"])
        self.assertEqual({alu["template_role"], regfile["template_role"]},
                         {"representative", "reused"})

        def normalized(nodes):
            points = [plan.slots[node] for node in nodes]
            x = min(point[0] for point in points)
            y = min(point[1] for point in points)
            return [(px-x, py-y) for px, py in points]

        self.assertEqual(normalized(alu["members"]), normalized(regfile["members"]))

    def test_connectivity_parent_plan_uses_real_module_boundaries(self):
        graph = hierarchy_graph()
        recognition = recognize(graph, analyze_nets(graph))
        plan = hierarchy_floorplan(
            graph, recognition, LayoutConfig(), strategy="connectivity",
        )
        parent = next(guide for guide in plan.guides
                      if guide["kind"] == "hierarchy_parent")
        self.assertEqual(parent["strategy"], "connectivity")
        self.assertGreaterEqual(parent["box_count"], 2)
        positions, wires = route_channels(
            graph, floorplan=plan, config=LayoutConfig(),
            net_info=analyze_nets(graph),
        )
        validate_layout(graph, {
            "components": build_tc_comps(graph, positions), "wires": wires,
        })

    def test_channels_search_evaluates_both_hierarchy_parent_strategies(self):
        graph = hierarchy_graph()
        debug = {}
        blob, stats = route_and_emit(
            graph, layout="channels", config=LayoutConfig(), debug=debug,
            verbose=False,
        )
        self.assertIn("hierarchical-regions",
                      [candidate["name"] for candidate in debug["candidates"]])
        self.assertNotIn("hierarchical-connectivity",
                         [candidate["name"] for candidate in debug["candidates"]])
        hierarchy_trials = debug["search"]["hierarchy_trials"]
        self.assertEqual(
            [trial["strategy"] for trial in hierarchy_trials],
            ["balanced", "connectivity"],
        )
        self.assertFalse(hierarchy_trials[0]["duplicate"])
        self.assertTrue(hierarchy_trials[1]["duplicate"])
        self.assertGreater(hierarchy_trials[-1]["cache"]["hits"], 0)
        self.assertTrue(blob)

    def test_hierarchy_planning_failure_keeps_ordinary_channel_candidate(self):
        graph = hierarchy_graph()
        debug = {}
        with patch(
            "verilog2tc.tc_hierarchy_regions.hierarchy_floorplan",
            side_effect=RuntimeError("invalid hierarchy template"),
        ):
            blob, stats = route_and_emit(
                graph, layout="channels", config=LayoutConfig(), debug=debug,
                verbose=False,
            )
        self.assertTrue(blob)
        rejected = [item["candidate"] for item in debug["rejected"]]
        self.assertIn("hierarchical-regions", rejected)
        self.assertIn("hierarchical-connectivity", rejected)
        self.assertFalse(stats["layout"].startswith("hierarchical-"))

    def test_module_register_bank_keeps_uniform_pitch_after_parent_routing(self):
        graph = register_bank()
        for node in range(len(graph.nodes)):
            graph.instance_paths[node] = ("registers",)
        recognition = recognize(graph, analyze_nets(graph))
        plan = hierarchy_floorplan(graph, recognition, LayoutConfig())
        positions, wires = route_channels(
            graph, floorplan=plan, config=LayoutConfig(),
            net_info=analyze_nets(graph),
        )
        self.assertFalse(mandatory_failures(check_invariants(
            graph, recognition, positions,
        )))
        validate_layout(graph, {
            "components": build_tc_comps(graph, positions), "wires": wires,
        })

    def test_template_signature_distinguishes_component_settings(self):
        graph = parameterized_module_graph()
        recognition = recognize(graph, analyze_nets(graph))
        plan = hierarchy_floorplan(graph, recognition, LayoutConfig())
        groups = {
            tuple(guide["scope"]): guide
            for guide in plan.guides if guide["kind"] == "hierarchy_macro"
            and guide["depth"] == 1
        }
        self.assertNotEqual(
            groups[("left",)]["template_signature"],
            groups[("right",)]["template_signature"],
        )
        self.assertEqual({
            groups[("left",)]["template_role"],
            groups[("right",)]["template_role"],
        }, {"representative"})

    def test_hierarchy_parent_strategies_share_module_layout_cache(self):
        graph = hierarchy_graph()
        recognition = recognize(graph, analyze_nets(graph))
        cache = HierarchyLayoutCache()
        hierarchy_floorplan(
            graph, recognition, LayoutConfig(), strategy="balanced", cache=cache,
        )
        first = cache.report()
        self.assertEqual(first["misses"], 2)
        self.assertEqual(first["hits"], 2)
        hierarchy_floorplan(
            graph, recognition, LayoutConfig(), strategy="connectivity", cache=cache,
        )
        second = cache.report()
        self.assertEqual(second["misses"], first["misses"])
        self.assertEqual(second["hits"], first["hits"] + 2)

    def test_parent_strategy_count_adapts_to_graph_size_and_effort(self):
        small = hierarchy_graph()
        normal = LayoutConfig()
        thorough = LayoutConfig(effort="thorough")
        fast = LayoutConfig(effort="fast")
        self.assertEqual(
            hierarchy_parent_strategies(small, normal),
            ("balanced", "connectivity"),
        )
        self.assertEqual(
            hierarchy_parent_strategies(small, thorough),
            ("balanced", "connectivity"),
        )
        self.assertEqual(hierarchy_parent_strategies(small, fast), ())

        big = SimpleNamespace(
            nodes=[{} for _ in range(500)],
            instance_paths={
                node: ("left" if node < 250 else "right",)
                for node in range(500)
            },
        )
        self.assertEqual(hierarchy_parent_strategies(big, normal), ("balanced",))
        self.assertEqual(
            hierarchy_parent_strategies(big, thorough),
            ("balanced", "connectivity"),
        )


if __name__ == "__main__":
    unittest.main()
