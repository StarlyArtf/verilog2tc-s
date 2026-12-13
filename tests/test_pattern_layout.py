import unittest

from tools.benchmark_topology_builtins import DESIGNS
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_network_topology import analyze_network_topology
from verilog2tc.tc_pattern_layout import generate_pattern_candidates
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tc_topology_patterns import (
    extract_topology_patterns,
    resolve_pattern_ownership,
)
from verilog2tc.tc_topology_layout import layout_topology
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


def candidates(name):
    graph = DESIGNS[name]()
    recognition = recognize(graph)
    topology = analyze_network_topology(graph, analyze_nets(graph), recognition)
    patterns = extract_topology_patterns(graph, recognition, topology)
    ownership = resolve_pattern_ownership(patterns, graph=graph)
    config = ConfigResolver.resolve(mode="topology").config
    return graph, generate_pattern_candidates(
        graph, patterns, ownership, config,
    )


class PatternLayoutTests(unittest.TestCase):
    def test_fork_generates_distinct_compact_geometry_candidates(self):
        graph, generated = candidates("fanout")
        names = {candidate.name for candidate in generated if candidate.pattern_kind == "fork"}
        grid = next(candidate for candidate in generated if candidate.name == "fork-grid")
        outputs = [
            node["id"] for node in graph.nodes if node["kind"] == "cc_output"
        ]
        xs = {grid.positions[node][0] for node in outputs}
        ys = [grid.positions[node][1] for node in outputs]

        self.assertGreaterEqual(len(names), 3)
        self.assertGreaterEqual(len(xs), 2)
        self.assertLess(max(ys)-min(ys), 64)
        self.assertEqual(set(grid.positions), set(range(len(graph.nodes))))

    def test_chain_candidate_advances_from_real_input_to_output(self):
        graph, generated = candidates("chain")
        chain = next(candidate for candidate in generated if candidate.pattern_kind == "chain")
        chain_nodes = [
            node["id"] for node in graph.nodes
            if node["kind"] not in {"cc_input", "cc_output"}
        ]

        self.assertTrue(chain_nodes)
        self.assertTrue(all(
            chain.positions[a][0] < chain.positions[b][0]
            for a, b in zip(chain_nodes, chain_nodes[1:])
        ))
        self.assertLess(
            chain.positions[chain_nodes[0]][0],
            chain.positions[chain_nodes[-1]][0],
        )

    def test_mux_join_candidates_follow_recognized_tree_levels(self):
        graph, generated = candidates("mux8")
        joins = [
            candidate for candidate in generated
            if candidate.name.startswith("join-")
        ]
        balanced = next(
            candidate for candidate in joins
            if candidate.name == "join-level-balanced"
        )
        muxes = [
            node["id"] for node in graph.nodes if node["kind"] == "mux_word"
        ]
        root = max(muxes, key=lambda node: balanced.positions[node][0])
        leaves = [node for node in muxes if node != root]

        self.assertGreaterEqual(len(joins), 3)
        self.assertTrue(all(
            balanced.positions[root][0] > balanced.positions[node][0]
            for node in leaves
        ))
        self.assertEqual(set(balanced.positions), set(range(len(graph.nodes))))

    def test_candidate_rotations_are_selected_from_legal_rotations(self):
        _, generated = candidates("fanout")

        self.assertTrue(generated)
        self.assertTrue(all(
            rotation in (0, 1, 2, 3)
            for candidate in generated
            for rotation in candidate.rotations.values()
        ))

    def test_layout_uses_port_legal_fork_candidate_and_rejects_grid(self):
        graph = DESIGNS["fanout"]()
        result = layout_topology(
            graph, ConfigResolver.resolve(mode="topology").config,
            max_expansions=4000,
        )
        topology = result.trace["pattern_layout"]
        outputs = [n["id"] for n in graph.nodes if n["kind"] == "cc_output"]

        self.assertEqual(topology["selected"], "fork-one-side")
        self.assertEqual(len({result.positions[n][0] for n in outputs}), 1)
        grid = next(
            item for item in topology["candidates"] if item["name"] == "fork-grid"
        )
        self.assertFalse(grid["accepted"])
        self.assertIn("grouping", grid["reason"])
        self.assertLess(result.metrics["area"], 800)
        self.assertEqual(topology["selected_pattern_kind"], "fork")

    def test_layout_selects_level_balanced_mux_tree(self):
        graph = DESIGNS["mux8"]()
        result = layout_topology(
            graph, ConfigResolver.resolve(mode="topology").config,
            max_expansions=4000,
        )
        topology = result.trace["pattern_layout"]

        self.assertEqual(topology["selected"], "join-level-balanced")
        self.assertEqual(topology["selected_pattern_kind"], "join")
        self.assertLess(result.metrics["wire_length"], 425)
        self.assertLess(result.metrics["wire_crossings"], 18)

    def test_chain_candidate_is_visible_in_trace(self):
        graph = DESIGNS["chain"]()
        result = layout_topology(
            graph, ConfigResolver.resolve(mode="topology").config,
            max_expansions=4000,
        )

        self.assertEqual(result.trace["pattern_layout"]["selected"], "chain-pin-growth")
        self.assertEqual(
            result.trace["pattern_layout"]["selected_pattern_kind"], "chain"
        )

    def test_bitops_shared_fork_order_reduces_crossings_without_area_growth(self):
        design, top = run_yosys_to_json(
            ["tests/test_bitops.v"], "bitops_unit", verbose=False
        )
        graph, _ = map_yosys_to_tc(design, top)
        result = layout_topology(
            graph, ConfigResolver.resolve(mode="topology").config,
            max_expansions=6000,
        )
        local = result.trace["local_pattern_layout"]

        self.assertIn(
            local["selected"],
            {"fork-sink-order", "fork-reverse-sink-order"},
        )
        self.assertLess(result.metrics["wire_crossings"], 58)
        self.assertLessEqual(result.metrics["area"], 2204)

    def test_fork_join_generates_row_and_column_candidates(self):
        graph = TCNetlist("fork_join_layout")
        source = graph.cc_input(1, "a")
        entry = graph.not1(source)
        left = graph.not1(entry)
        right = graph.not1(entry)
        join = graph.xor1(left, right)
        graph.cc_output(join, 1, "y")
        recognition = recognize(graph)
        topology = analyze_network_topology(
            graph, analyze_nets(graph), recognition
        )
        patterns = extract_topology_patterns(graph, recognition, topology)
        ownership = resolve_pattern_ownership(patterns, graph=graph)
        generated = generate_pattern_candidates(
            graph, patterns, ownership,
            ConfigResolver.resolve(mode="topology").config,
        )
        names = {
            candidate.name for candidate in generated
            if candidate.pattern_kind == "fork_join"
        }

        self.assertEqual(names, {
            "fork-join-parallel-rows",
            "fork-join-parallel-columns",
        })

    def test_unseen_five_consumer_fanout_uses_generic_fork_rule(self):
        graph = TCNetlist("new_fanout_fixture")
        source = graph.cc_input(1, "source")
        for index in range(5):
            graph.cc_output(source, 1, f"y{index}")
        result = layout_topology(
            graph, ConfigResolver.resolve(mode="topology").config,
            max_expansions=4000,
        )

        self.assertEqual(
            result.trace["pattern_layout"]["selected"], "fork-one-side"
        )
        self.assertLess(result.metrics["area"], 600)

    def test_unseen_fanout_sizes_keep_multi_column_candidates(self):
        for count in (3, 5, 9):
            graph = TCNetlist(f"new_fanout_{count}_fixture")
            source = graph.cc_input(1, "source")
            for index in range(count):
                graph.cc_output(source, 1, f"y{index}")
            recognition = recognize(graph)
            topology = analyze_network_topology(
                graph, analyze_nets(graph), recognition
            )
            patterns = extract_topology_patterns(
                graph, recognition, topology
            )
            ownership = resolve_pattern_ownership(patterns, graph=graph)
            generated = generate_pattern_candidates(
                graph, patterns, ownership,
                ConfigResolver.resolve(mode="topology").config,
            )
            grid = next(
                candidate for candidate in generated
                if candidate.name == "fork-grid"
            )
            outputs = [
                node["id"] for node in graph.nodes
                if node["kind"] == "cc_output"
            ]
            xs = {grid.positions[node][0] for node in outputs}
            ys = [grid.positions[node][1] for node in outputs]

            self.assertGreater(len(xs), 1)
            self.assertLess(max(ys) - min(ys), 8 * count)

    def test_unseen_four_to_one_mux_uses_recognized_levels(self):
        graph = TCNetlist("new_mux4_fixture")
        data = [graph.cc_input(8, f"d{index}") for index in range(4)]
        selects = [graph.cc_input(1, f"s{index}") for index in range(2)]
        left = graph.mux(selects[0], data[0], data[1], 8)
        right = graph.mux(selects[0], data[2], data[3], 8)
        graph.cc_output(graph.mux(selects[1], left, right, 8), 8, "y")
        result = layout_topology(
            graph, ConfigResolver.resolve(mode="topology").config,
            max_expansions=4000,
        )

        self.assertEqual(
            result.trace["pattern_layout"]["selected"], "join-level-balanced"
        )


if __name__ == "__main__":
    unittest.main()
