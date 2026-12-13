"""Compile one Verilog design with semantic and topology layout for comparison."""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_layout_debug import write_debug
from verilog2tc.tc_topology_benchmark import compare_layouts
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("verilog", nargs="+", type=Path)
    parser.add_argument("-t", "--top", required=True)
    parser.add_argument("-o", "--output", type=Path, default=Path("out/topology"))
    parser.add_argument(
        "-l", "--layout", nargs="+", default=("semantic", "topology"),
        choices=("semantic", "topology"),
    )
    parser.add_argument("-c", "--config", type=Path)
    args = parser.parse_args(argv)

    design, top = run_yosys_to_json(
        [str(path) for path in args.verilog], top_module=args.top, verbose=True,
    )
    graph, _ = map_yosys_to_tc(design, top)
    config = LayoutConfig.from_file(args.config) if args.config else LayoutConfig()
    args.output.mkdir(parents=True, exist_ok=True)

    def export(layout, blob, stats, debug, elapsed):
        directory = args.output / layout
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "circuit.data").write_bytes(blob)
        write_debug(
            directory / "layout_debug", debug, graph,
            layout=True, routing=True, svg=True,
        )

    report = compare_layouts(
        graph, config, layouts=tuple(args.layout), observer=export,
    )
    result = {
        "design": graph.name,
        "top": top,
        "components": len(graph.nodes),
        "results": report,
    }
    (args.output / "comparison.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    for layout, metrics in report.items():
        print(
            f"{layout}: selected={metrics['selected']} "
            f"area={metrics['area']} length={metrics['wire_length']} "
            f"bends={metrics['wire_bends']} crossings={metrics['wire_crossings']} "
            f"fallback={metrics['fallback']} "
            f"independent={metrics['independent_completion']} "
            f"strategies={metrics['strategy_counts']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
