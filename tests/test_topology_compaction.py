import unittest

from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_local_geometry import optimize_local_geometry
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_topology_compaction import compact_topology, refine_residual
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


class TopologyCompactionTests(unittest.TestCase):
    def test_alu_compacts_with_readback_main_trunks_and_reduced_control_length(self):
        design, top = run_yosys_to_json(["tests/wide_vector_alu.v"], "ALU")
        graph, _ = map_yosys_to_tc(design, top)
        config = LayoutConfig()
        debug = {}
        blob, _ = route_and_emit(graph, layout="channels", reserve_tracks=True, config=config, debug=debug, verbose=False)
        stages, trace = compact_topology(graph, parse_circuit_bytes(blob), debug, config)
        self.assertEqual(list(stages), [
            "baseline", "auxiliary_attachment", "channel_compaction", "constraint_compaction", "final",
        ])
        baseline = stages["baseline"].metrics
        final = stages["final"].metrics
        self.assertLess(final["layout_area"], baseline["layout_area"] * 0.7)
        self.assertLess(final["io_types_wire_length"], baseline["io_types_wire_length"])
        self.assertEqual(final["logical_bus_track_retention"], {"used": 4, "required": 4})
        self.assertLessEqual(final["crossing_count"], baseline["crossing_count"])
        self.assertTrue(all(stage.metrics["logical_bus_track_retention"] == {"used": 4, "required": 4}
                            for stage in stages.values()))
        areas = [stage.metrics["layout_area"] for stage in stages.values()]
        self.assertEqual(areas, sorted(areas, reverse=True))
        self.assertTrue(any(entry["accepted"] for entry in trace["attachment"]))
        self.assertTrue(trace["channels"])
        self.assertTrue(any(entry["accepted"] for entry in trace["constraints"]))
        self.assertTrue(trace["joint"]["accepted"])

        before = stages["final"]
        after, residual = refine_residual(graph, debug["recognition"], before, config)
        self.assertLess(after.metrics["io_types_wire_length"], final["io_types_wire_length"])
        self.assertLess(after.metrics["largest_empty_rectangle"]["area"],
                        final["largest_empty_rectangle"]["area"])
        self.assertLessEqual(after.metrics["crossing_count"], final["crossing_count"])
        self.assertEqual(after.metrics["logical_bus_track_retention"], {"used": 4, "required": 4})
        self.assertTrue(any(trial["accepted"] for trial in residual["candidates"]))
        self.assertTrue(all(before.readback.wires[net] == after.readback.wires[net]
                            for net in before.readback.wires
                            if "io_types" not in before.readback.nets[net]["names"]))

        stages, local = optimize_local_geometry(graph, debug["recognition"], after, config)
        self.assertEqual(list(stages), [
            "before", "sink_driven", "fork_join_folding", "local_reordering",
            "two_dimensional_compaction",
        ])
        compacted = stages["two_dimensional_compaction"]
        self.assertLess(compacted.metrics["total_wire_length"], after.metrics["total_wire_length"])
        self.assertLessEqual(compacted.metrics["crossing_count"], after.metrics["crossing_count"])
        self.assertEqual(compacted.metrics["logical_bus_track_retention"], {"used": 4, "required": 4})
        previous = stages["local_reordering"].coordinates()
        self.assertTrue(any(
            trial["accepted"] and any(previous[n][0] != x and previous[n][1] != y
                                      for n, (x, y) in trial["moves"].items())
            for trial in local["two_dimensional_compaction"]
        ))
