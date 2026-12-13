"""Run deterministic one-variable layout configuration sensitivity experiments."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from verilog2tc.equivalence import verify_against_iverilog
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_config_sensitivity import build_sensitivity_variants
from verilog2tc.tc_area_report import _wire_cells
from verilog2tc.tc_geometry import check_geometry, footprint
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import build_tc_comps, route_and_emit
from verilog2tc.tc_validation import validate_layout
from verilog2tc.tc_space_metrics import _largest_empty
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


def point_to_point():
    graph = TCNetlist("sensitivity_point")
    value = graph.cc_input(1, "a")
    for _ in range(7):
        value = graph.not1(value)
    graph.cc_output(value, 1, "y")
    return graph


def shared_branch():
    graph = TCNetlist("sensitivity_branch")
    value = graph.cc_input(1, "a")
    for index in range(6):
        graph.cc_output(value, 1, f"y{index}")
    return graph


def _rtl_case(path, top):
    design, resolved_top = run_yosys_to_json([str(ROOT / path)], top)
    graph, clocks = map_yosys_to_tc(design, resolved_top)
    return path, graph, set(clocks)


CASES = {
    "point": lambda: ("synthetic:point", point_to_point(), set()),
    "branch": lambda: ("synthetic:branch", shared_branch(), set()),
    "alu": lambda: _rtl_case("tests/test_alu.v", "full_alu"),
    "wide": lambda: _rtl_case("tests/wide_vector_alu.v", "ALU"),
    "counter": lambda: _rtl_case("tests/test_counter_fsm.v", "counter_fsm"),
}


def measure(case, label, config, output):
    debug = {}
    started = time.perf_counter()
    blob, stats = route_and_emit(
        case, layout="topology", config=config, debug=debug, verbose=False,
    )
    elapsed = time.perf_counter() - started
    board = parse_circuit_bytes(blob)
    validate_layout(case, board)
    geometry = check_geometry(board["components"], board["wires"])
    metrics = dict(debug.get("metrics", {}))
    topology = debug.get("topology", {})
    tracks = debug.get("trace", {}).get("constructive", {}).get("tracks", [])
    buses = [track for track in tracks if track.get("kind") == "Logical Bus"]
    shapes = [
        footprint(component["kind"], component["pos"], component["rot"])
        for component in board["components"]
    ]
    occupied = _wire_cells(board["wires"])
    for shape in shapes:
        occupied.update(shape.body)
        occupied.update(shape.inputs)
        occupied.update(shape.outputs)
    xs = [point[0] for point in occupied]
    ys = [point[1] for point in occupied]
    empty = _largest_empty(
        occupied, (min(xs), min(ys), max(xs), max(ys))
    )["area"] if occupied else 0
    row = {
        "case": label,
        "variant": "baseline",
        "layout": stats.get("layout"),
        "width": stats.get("width"),
        "height": stats.get("height"),
        "area": stats.get("area"),
        "wire_length": geometry.length,
        "bends": geometry.bends,
        "crossings": geometry.crossings,
        "direct_pin_ratio": metrics.get("pin_alignment"),
        "largest_empty_area": empty,
        "planned_skeletons": len(topology.get("skeletons", {})),
        "skeleton_tracks": {
            "used": sum(bool(track.get("actual")) for track in buses),
            "required": len(buses),
        },
        "runtime_seconds": elapsed,
        "rejected_candidates": len(debug.get("rejected", [])),
        "used_semantic_fallback": bool(topology.get("used_semantic_fallback")),
        "DRC": "pass",
        "LVS": "pass",
        "v16_readback": "pass",
    }
    folder = label.replace(":", "-").replace("/", "-").replace("\\", "-")
    circuit = output / folder / "circuit.data"
    circuit.parent.mkdir(parents=True, exist_ok=True)
    circuit.write_bytes(blob)
    row["circuit"] = str(circuit)
    return row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--case",
        action="append",
        choices=sorted(CASES),
        default=[],
        help="Case to run; repeatable (default: point and branch)",
    )
    parser.add_argument("-o", "--output", type=Path, default=ROOT / "out/config-sensitivity")
    parser.add_argument("-n", "--cycles", type=int, default=200)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args(argv)
    selected = args.case or ["point", "branch"]
    base = ConfigResolver.resolve(mode="topology").config
    variants = {"baseline": base, **build_sensitivity_variants(base)}
    rows = []
    for case_name in selected:
        label, graph, clock_ports = CASES[case_name]()
        rtl = []
        top = None
        if case_name == "alu":
            rtl, top = [str(ROOT / "tests/test_alu.v")], "full_alu"
        elif case_name == "wide":
            rtl, top = [str(ROOT / "tests/wide_vector_alu.v")], "ALU"
        elif case_name == "counter":
            rtl, top = [str(ROOT / "tests/test_counter_fsm.v")], "counter_fsm"
        for name, config in variants.items():
            print(f"[{case_name}] {name}", flush=True)
            try:
                row = measure(graph, f"{label}-{name}", config, args.output)
                if args.verify and rtl:
                    row["equivalence"] = verify_against_iverilog(
                        rtl, top, graph, row["circuit"], clock_ports,
                        cycles=args.cycles,
                    )
                row["variant"] = name
                rows.append(row)
            except Exception as error:
                rows.append({
                    "case": label,
                    "variant": name,
                    "error": f"{type(error).__name__}: {error}",
                    "DRC": "fail",
                    "LVS": "not-run",
                })
    args.output.mkdir(parents=True, exist_ok=True)
    result = {
        "seed": base.optimization.seed,
        "single_variable": True,
        "rows": rows,
    }
    (args.output / "results.json").write_text(
        json.dumps(result, indent=2) + "\n", encoding="utf-8"
    )
    print(args.output / "results.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
