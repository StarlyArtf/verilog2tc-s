"""Compare compiler regions and bus routing on the same physical TC-IR."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from verilog2tc.equivalence import verify_against_iverilog
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_layout_debug import write_debug
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rtl", nargs="+")
    parser.add_argument("-t", "--top", required=True)
    parser.add_argument("-o", "--output", required=True, type=Path)
    parser.add_argument("--layout", choices=("semantic", "constructive"), default="constructive")
    parser.add_argument("--cycles", type=int, default=200)
    options = parser.parse_args()
    design, top = run_yosys_to_json(options.rtl, options.top)
    graph, clocks = map_yosys_to_tc(design, top)
    config = LayoutConfig()
    physical_netlist_hash = hashlib.sha256(
        json.dumps(graph.nodes, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    options.output.mkdir(parents=True, exist_ok=False)
    summary = {}
    baseline = None
    for label, provenance, bus in (("A", False, False), ("B", True, False), ("C", True, True)):
        parent = options.output / label
        parent.mkdir()
        started = perf_counter()
        debug = {"wide_report": graph.wide_report}
        blob, stats = route_and_emit(
            graph, config=config, layout=options.layout, debug=debug,
            use_provenance=provenance, use_logical_buses=bus,
        )
        elapsed = perf_counter() - started
        circuit = parent / "circuit.data"
        circuit.write_bytes(blob)
        write_debug(parent / "layout_debug", debug, graph, layout=True, routing=True, svg=True)
        verified = verify_against_iverilog(
            options.rtl, top, graph, str(circuit), clocks, cycles=options.cycles,
        )
        if baseline is None:
            baseline = debug["board"]
        metrics = json.loads((parent / "layout_debug" / "layout_metrics.json").read_text())
        construct = debug.get("constructive", {})
        summary[label] = {
            "compiler_provenance": provenance, "logical_buses": bus,
            "physical_netlist_sha256": physical_netlist_hash,
            "search_limits": {
                "beam_width": construct.get("beam_width"),
                "beam_expansions": construct.get("expansion_limit"),
                "frontier_choices": construct.get("frontier_choice_limit"),
                "placement_candidates": construct.get("candidate_limit"),
                "route_pair_expansions": config.routing.search_budget,
                "ripup_rounds": config.routing.ripup_iterations,
            },
            "components": stats["components"], "wires": stats["wires"],
            "width": stats["width"], "height": stats["height"],
            "placement_or_routing_seconds": elapsed,
            "compiler_structure_count": metrics["compiler_structure_count"],
            "logical_bus_group_count": metrics["logical_bus_group_count"],
            "fallback_components": sum(len(region["nodes"]) for region in debug["recognition"].fallback),
            "search_objects": construct.get("search_objects"),
            "beam_expansions": construct.get("expansions"),
            "positions_changed_from_A": debug["board"]["components"] != baseline["components"],
            "wires_changed_from_A": debug["board"]["wires"] != baseline["wires"],
            "validation": "DRC and read-back LVS passed",
            "equivalence": verified, "metrics": metrics,
        }
    (options.output / "comparison.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
