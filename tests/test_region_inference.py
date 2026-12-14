import json
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.benchmark_topology_builtins import register_bank
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_debug import write_debug
from verilog2tc.tc_region_inference import local_distance, region_neighbors
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_validation import validate_layout
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


def parallel(g, prefix=""):
    a, b = (g.cc_input(8, prefix+k) for k in "ab")
    sel = g.cc_input(1, prefix+"sel")
    add = g.add(a, b, 8)
    cmp = g.ltu(a, b, 8)
    extended = g.concat2(cmp, g.const(0, 7))
    join = g.mux(sel, add, extended)
    g.cc_output(join, 8, prefix+"out")
    return a, b, sel, add, cmp, extended, join


class RegionInferenceTests(unittest.TestCase):
    def test_unlabelled_flat_graph_preserves_physical_adapters_and_cut_pins(self):
        g = TCNetlist()
        a, b, sel, add, cmp, extended, join = parallel(g)
        for n in g.nodes:
            n["label"] = ""
        before = deepcopy(g.nodes)
        recognition = recognize(g)
        region, = recognition.regions
        self.assertEqual(region.kind, "parallel_select")
        self.assertEqual(set(region.members), {add, cmp, extended, join})
        self.assertEqual(region.evidence["shared_operands"], (a, b))
        self.assertEqual(region.evidence["exclusive_adapters"], [extended])
        self.assertIn((sel, join, 0, 1, "CONTROL"), region.inputs)
        self.assertEqual(len(region.inputs), 6)
        self.assertEqual(region.outputs, ((join, join+1, 0, 8, "DATA"),))
        self.assertEqual(before, g.nodes)
        neighbors = region_neighbors(recognition)
        self.assertEqual(neighbors[cmp], {extended})
        self.assertEqual(local_distance(cmp, (1, 3), {extended: (3, 4)}, neighbors), 3)

    def test_controls_and_hierarchy_cannot_create_a_data_group(self):
        g = TCNetlist()
        a, b, c, d = [g.cc_input(8, k) for k in "abcd"]
        sel = g.cc_input(1, "rst")
        for i in range(8):
            first, second = g.add(a, b, 8), g.andw(c, d, 8)
            g.instance_paths[first] = g.instance_paths[second] = ("alu",)
            g.cc_output(g.mux(sel, first, second), 8, str(i))
        self.assertFalse(recognize(g).regions)

    def test_nonexclusive_result_is_a_boundary(self):
        g = TCNetlist()
        cmp = parallel(g)[4]
        g.cc_output(cmp, 1, "flag")
        self.assertFalse(recognize(g).regions)

    def test_minimal_join_excludes_unrelated_downstream_mux(self):
        g = TCNetlist()
        a, b, c, d = [g.cc_input(8, k) for k in "abcd"]
        sel = g.cc_input(1, "s")
        first = g.mux(sel, g.add(a, b, 8), g.andw(a, b, 8))
        second = g.mux(sel, g.add(c, d, 8), g.xorw(c, d, 8))
        root = g.mux(g.cc_input(1, "t"), first, second)
        g.cc_output(root, 8, "y")
        regions = recognize(g).regions
        self.assertEqual({r.joins for r in regions}, {(first,), (second,)})
        self.assertFalse(set(regions[0].members) & set(regions[1].members))

    def test_shared_write_independent_enables_and_multiple_read_ports(self):
        g = TCNetlist()
        data = g.cc_input(8, "d")
        a, b = (g.cc_input(1, name) for name in ("e0", "e1"))
        regs = g.register(8, a, data), g.register(8, b, data)
        for i in range(2):
            g.cc_output(g.mux(g.cc_input(1, str(i)), *regs), 8, "out"+str(i))
        region, = recognize(g).regions
        self.assertEqual(region.kind, "storage_access")
        self.assertEqual(region.branches, regs)
        self.assertEqual(len(region.joins), 2)
        self.assertNotIn(data, region.members)
        g.wire_register(regs[1], a, data)
        self.assertFalse(recognize(g).regions)

    def test_guided_placement_competes_without_splitting_rigid_templates(self):
        g = register_bank()
        parallel(g, "p")
        debug = {}
        blob, stats = route_and_emit(g, verbose=False, debug=debug)
        validate_layout(g, parse_circuit_bytes(blob, legacy_fallback=False))
        candidates = {
            candidate["name"]: candidate
            for trial in debug["engine_trials"]
            for candidate in trial["candidates"]
        }
        self.assertIn("regional-columns", candidates)
        guided = candidates["regional-guided"]["regional"]
        self.assertTrue(any(r.get("guided_edges") for r in guided["regions"]))
        self.assertTrue(any(r["variant"] == "fixed" for r in guided["regions"]
                            if r["strategy"] == "shared_pitch"))
        owners = guided["ports"] + [n for r in guided["regions"] for n in r["nodes"]]
        self.assertEqual(sorted(owners), list(range(len(g.nodes))))
        self.assertEqual(stats["layout_metrics"]["mandatory_invariant_failures"], 0)
        with TemporaryDirectory() as directory:
            write_debug(Path(directory), debug, g, layout=True, routing=False, svg=False)
            report, = json.loads((Path(directory)/"inferred_regions.json").read_text())
            self.assertEqual(report["id"], stats["search"]["inferred_regions"][0])
            self.assertTrue(all(v > 0 for v in report["span"]))

    def test_real_alu_survives_removal_of_source_metadata(self):
        graph, _ = map_yosys_to_tc(*run_yosys_to_json(
            ["examples/rv32i_hierarchical.v"], "rv32i_alu"))
        original = recognize(graph).regions
        graph.name = "anonymous"
        for n in graph.nodes:
            n["label"] = ""
        graph.instance_paths.clear()
        graph.signal_bits.clear()
        graph.provenance.clear()
        stripped = recognize(graph, use_provenance=False).regions
        self.assertEqual([r.members for r in stripped], [r.members for r in original])
        self.assertTrue(any(r.kind == "parallel_select" and len(r.branches) >= 4
                            and len(r.evidence["exclusive_adapters"]) >= 2 for r in stripped))


    def test_cpu_shared_read_trees_stop_at_storage_boundaries(self):
        # Keep the discrete bank for the region recognizer. O2 infers native SRAM.
        graph, _ = map_yosys_to_tc(*run_yosys_to_json(["examples/rv32i.v"], "rv32i"), opt_level=1)
        graph.instance_paths.clear()
        graph.provenance.clear()
        result = recognize(graph, use_provenance=False)
        banks = [r for r in result.regions if r.kind == "storage_access"]
        bank = max(banks, key=lambda r: len(r.branches))
        self.assertGreaterEqual(len(bank.branches), 30)
        self.assertGreater(len(bank.joins), len(bank.branches))
        self.assertNotIn(bank.evidence["shared_write"], bank.members)
        self.assertTrue(any(r.kind == "parallel_select" for r in result.regions))
        owned = [n for region in result.regions for n in region.members]
        self.assertEqual(len(owned), len(set(owned)))

    def test_shared_instance_only_breaks_ties_for_overlapping_joins(self):
        g = TCNetlist()
        a, b, c, d = [g.cc_input(8, k) for k in "abcd"]
        sel = g.cc_input(1, "s")
        first = g.add(a, b, 8)
        left, right = g.andw(c, d, 8), g.xorw(c, d, 8)
        g.instance_paths[left] = g.instance_paths[right] = ("u",)
        x = g.mux(sel, first, left)
        y = g.mux(sel, g.orw(a, b, 8), right)
        g.cc_output(g.mux(g.cc_input(1, "t"), x, y), 8, "out")
        chosen, = recognize(g).regions
        self.assertEqual(chosen.branches, (left, right))
        self.assertTrue(chosen.evidence["shared_instance"])
        stripped, = recognize(g, use_provenance=False).regions
        self.assertIn(first, stripped.branches)
        self.assertFalse(stripped.evidence["shared_instance"])
