"""Stage 3 Observatory views of actual TC v16 readback."""

import hashlib
import json
from html import escape
from pathlib import Path
from time import monotonic

from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_geometry import footprint
from verilog2tc.tc_macro_placement import pin_driven_proposals
from verilog2tc.tc_physical_geometry import capture_geometry
from verilog2tc.tc_physical_macro import build_macro_tree, net_partition
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tc_layout_quality import _net_geometries, measure_physical_layout
from verilog2tc.tc_layout_quality_report import _circuit_bytes
from verilog2tc.tc_macro_experiment import (MacroLevel, MacroRouter, _read_placement,
                                            _routed_wires, run_macro_layout)
from verilog2tc.tc_quality_preview import render_contact_sheet, render_preview
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_validation import validate_layout


CASES = ("chain", "full_adder", "fanout", "mux8", "register_bank", "ripple4", "counter", "bitops", "wide")
STAGES = ("baseline", "geometry_contract", "physical_macro", "recursive_composition", "shape_variants", "final")


def _write(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _board_hash(board):
    return hashlib.sha256(json.dumps([board["components"], board["wires"]], sort_keys=True).encode()).hexdigest()


def _tree_items(node):
    yield node
    for child in node["children"]:
        yield from _tree_items(child)


def _line(points, color, label):
    path = " ".join(f"{x},{y}" for x, y in points)
    return (f'<polyline points="{path}" fill="none" stroke="{color}" stroke-width=".26">'
            f'<title>{escape(label)}</title></polyline>')


def _overlays(graph, board, trace):
    geometry = validate_layout(graph, board)
    groups = [item for item in _tree_items(trace["hierarchy"])
              if item["kind"] not in {"root", "primitive"}]
    palette = ("#0072b2", "#d55e00", "#009e73", "#cc79a7")
    outline, occupied, inner, outer, ports, failures = [], [], [], [], [], []
    for i, group in enumerate(groups):
        color = palette[i % len(palette)]
        cells = {point for node in group["leaves"] for point in (*geometry.footprints[node].body,
                  *geometry.footprints[node].inputs, *geometry.footprints[node].outputs)}
        if cells:
            xs, ys = zip(*cells)
            outline.append(f'<rect x="{min(xs)-.5}" y="{min(ys)-.5}" width="{max(xs)-min(xs)+1}" '
                           f'height="{max(ys)-min(ys)+1}" fill="none" stroke="{color}" '
                           f'stroke-width=".20"><title>{escape(group["id"])}</title></rect>')
        for x, y in sorted(cells):
            occupied.append(f'<rect x="{x-.36}" y="{y-.36}" width=".72" height=".72" '
                            f'fill="{color}" fill-opacity=".38"/>')
        ox, oy = group["origin"]
        for net, line in group["local_routes"]:
            inner.append(_line([(ox+x, oy+y) for x, y in line], color, f"internal net {net}"))
        for port in group["ports"]:
            for (x, y), _, committed in port["access"]:
                ports.append(f'<circle cx="{ox+x}" cy="{oy+y}" r=".45" fill="{color}">'
                             f'<title>net {port["net_id"]}</title></circle>')
                for px, py in committed:
                    ports.append(_line([(ox+x, oy+y), (ox+px, oy+py)], color, "committed access"))
    for net, line in trace["hierarchy"]["local_routes"]:
        ox, oy = trace["hierarchy"]["origin"]
        outer.append(_line([(ox+x, oy+y) for x, y in line], "#0072b2", f"parent net {net}"))
    shared = [
        _line([start, end], "#e69f00", f"shared net {net}")
        for net, geometry in _net_geometries(graph, board).items() if len(geometry.sinks) > 2
        for start, end in sorted(geometry.edges)
    ]
    for issue in trace["pin_diagnostics"]:
        x, y = issue["conflict_point"]
        failures.append(f'<circle cx="{x}" cy="{y}" r=".7" fill="none" stroke="#d55e00">'
                        f'<title>{escape(issue["code"])}</title></circle>')
    return {
        "macro_hierarchy": outline, "macro_occupancy": occupied, "macro_internal_routes": inner,
        "macro_external_routes": outer, "macro_boundary_ports": ports,
        "macro_conflicts": failures, "macro_shared_skeleton": shared,
    }


def _stats(graph, board, trace):
    physical = measure_physical_layout(graph, board)
    nodes = list(_tree_items(trace["hierarchy"]))
    groups = [node for node in nodes if node["kind"] not in {"root", "primitive"}]

    def depth(node):
        return 1 + max((depth(child) for child in node["children"]), default=0)

    internal_nets = {net for node in groups for net, _ in node["local_routes"]}
    boundary_nets = {port["net_id"] for node in groups for port in node["ports"]}
    lengths = _net_geometries(graph, board)
    accepted = sum(item["accepted"] for item in trace["candidates"])
    return {
        "readback": physical, "macro_count": len(groups),
        "macro_depth": max(0, depth(trace["hierarchy"]) - 2) if groups else 0,
        "leaf_component_count": trace["leaf_component_count"],
        "top_level_search_object_count": trace["top_level_search_object_count"],
        "macro_variant_count": len(trace["candidates"]),
        "macro_variant_selection_count": accepted,
        "macro_cache_hit_count": trace["budget"]["validated_cache_hits"],
        "internal_net_count": len(internal_nets),
        "boundary_net_count": len(boundary_nets),
        "boundary_access_point_count": sum(len(p["access"]) for node in groups for p in node["ports"]),
        "internal_wire_length": sum(lengths[n].length for n in internal_nets),
        "inter_macro_wire_length": sum(lengths[n].length for n in boundary_nets - internal_nets),
        "macro_placement_attempts": len(trace["candidates"]),
        "macro_routing_attempts": trace["budget"]["board_trials"],
        "macro_rejection_count": len(trace["candidates"]) - accepted,
        "macro_rollback_count": sum(record["rolled_back"] for record in trace["candidates"]),
        "pin_escape_conflict_count": sum(item["code"] == "PIN_ESCAPE_CONFLICT"
                                         for item in trace["pin_diagnostics"]),
        **trace["flatten"],
    }


def _emit(folder, graph, board, blob, trace):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "circuit.data").write_bytes(blob)
    preview = render_preview(graph, board, title=f'{graph.name} · {trace["level"]}')
    (folder / "preview.svg").write_text(preview, encoding="utf-8")
    for name, overlay in _overlays(graph, board, trace).items():
        (folder / f"{name}.svg").write_text(
            preview.replace("</svg>", "".join(overlay) + "</svg>"), encoding="utf-8",
        )
    files = {
        "macro_hierarchy": trace["hierarchy"], "macro_variants": trace["candidates"],
        "macro_boundary_ports": {node["id"]: node["ports"] for node in _tree_items(trace["hierarchy"])},
        "macro_composition_trace": trace,
        "macro_rejections": [record for record in trace["candidates"] if not record["accepted"]],
        "flatten_validation": trace["flatten"], "routing_budget_report": trace["budget"],
        "metrics": _stats(graph, board, trace),
    }
    for name, value in files.items():
        _write(folder / f"{name}.json", value)
    return files["metrics"]


def _strong_details(graph, board, group, nets):
    positions, rotations, _ = _read_placement(graph, board)
    geometry = _net_geometries(graph, board)
    internal, boundary = net_partition(group, nets)
    return {
        "members": sorted(group.leaves),
        "footprints": {
            node: sorted(footprint(graph.nodes[node]["kind"], positions[node], rotations[node]).body)
            for node in sorted(group.leaves)
        },
        "internal": {net: {"length": geometry[net].length, "turns": geometry[net].turns}
                     for net in sorted(internal)},
        "boundary": [{
            "net_id": net, "role": nets[net].role, "width": nets[net].width,
            "driver": nets[net].driver.node, "source_point": geometry[net].driver,
            "sinks": [(pin.node, pin.index, point)
                      for pin, point in zip(nets[net].sinks, geometry[net].sinks, strict=True)],
            "length": geometry[net].length,
            "shared_input": nets[net].driver.node not in group.leaves and len(nets[net].sinks) > 1,
            "mux_sink": any(graph.nodes[pin.node]["kind"].startswith("mux_") for pin in nets[net].sinks),
        } for net in sorted(boundary)],
        "board_metrics": measure_physical_layout(graph, board),
    }


def _special(graph, before, config, directory, case, verify, cycles):
    target = directory / "wide-special"
    target.mkdir(exist_ok=True)
    nets = analyze_nets(graph)
    tree = build_macro_tree(graph, recognize(graph, nets), strong_only=True)
    group = next((item for item in tree.children if item.kind == "strong" and
                  any(graph.nodes[node]["kind"] == "neg" for node in item.leaves)), None)
    if group is None:
        _write(target / "report.json", {"status": "no verified subtraction dependency"})
        return
    positions, rotations, seeds = _read_placement(graph, before)
    result = {"A": _strong_details(graph, before, group, nets)}
    local = []
    for proposal in pin_driven_proposals(graph, tree, nets, positions, rotations, MacroLevel.E,
                                         wires=seeds, limit=2):
        router = MacroRouter(graph, proposal.positions, config=config, nets=nets, rotations=proposal.rotations)
        solved = []
        for identity in sorted(proposal.internal):
            source, sinks = router.terminals(nets[identity])
            if router._route_net(identity, source, sinks):
                solved.append(identity)
        segments = _routed_wires(router, solved)
        contract = capture_geometry(graph, proposal.positions, proposal.rotations, segments, nets)
        local.append({
            "id": proposal.id, "scope": proposal.scope, "members": sorted(group.leaves),
            "positions": {node: proposal.positions[node] for node in sorted(group.leaves)},
            "internal_wire_length": sum(abs(a[0]-b[0])+abs(a[1]-b[1]) for wire in segments
                                        for a, b in zip(wire["points"], wire["points"][1:])),
            "completed_nets": solved, "internal_routes": segments,
            "pin_access": [vars(pin) for pin in contract.pin_access if pin.node in group.leaves],
            "state": "local_internal_completed" if set(solved) == proposal.internal else "unrouted",
        })
    result["B"] = {"completion": "local_only", "attempts": local}
    variants = {}
    for phase, level in (("C", MacroLevel.D), ("D", MacroLevel.E)):
        board, trace = run_macro_layout(graph, before, config, level, strong_only=True)
        trace["level"] = phase
        _emit(target / "variants" / phase, graph, board, _circuit_bytes(board), trace)
        variants[phase] = {"validation_status": {}}
        result[phase] = {
            "completion": trace["completion"], "candidate": trace["selected"],
            "attempts": trace["candidates"], **_strong_details(graph, board, group, nets),
        }
    if verify:
        verify(case, {"_path": str(target), "variants": variants}, cycles)
        for phase, variant in variants.items():
            result[phase]["verification"] = variant["validation_status"]
    for phase in ("E", "F"):
        folder = directory / "variants" / phase
        circuit = folder / "circuit.data"
        if circuit.exists():
            board = parse_circuit_bytes(circuit.read_bytes(), legacy_fallback=False)
            trace = json.loads((folder / "macro_composition_trace.json").read_text(encoding="utf-8"))
            result[phase] = {"completion": trace["completion"], "candidate": trace["selected"],
                             **_strong_details(graph, board, group, nets)}
    _write(target / "report.json", result)


def run_matrix(args, config, load_case, verify):
    root = Path(args.output)
    root.mkdir(parents=True, exist_ok=True)
    summary = {}
    stable = Path(__file__).resolve().parents[1] / "out/layout-quality/stage25-final"
    for name in args.case or CASES:
        case = load_case(name)
        graph = case["graph"]
        print(f"[Stage 3] {name}", flush=True)
        signature = hashlib.sha256(json.dumps(graph.nodes, sort_keys=True).encode()).hexdigest()
        frozen = stable / name / "variants/E/circuit.data"
        frozen_report = stable / name / "report.json"
        spacing = ()
        if frozen.exists() and frozen_report.exists() and not (args.layout_config or args.effort or args.layout_seed):
            from tools.affinity_observatory import _signature
            stage25_signature = json.loads(frozen_report.read_text(encoding="utf-8"))["config_signature"]
            from dataclasses import asdict
            if stage25_signature != _signature(asdict(config)):
                raise ValueError("Frozen Stage 2.5 effective configuration differs")
            baseline_blob = frozen.read_bytes()
            baseline_source = str(frozen)
        else:
            debug = {}
            baseline_blob, _ = route_and_emit(graph, layout="topology", config=config,
                                              debug=debug, verbose=False)
            spacing = debug.get("topology", {}).get("spacing", {}).get("decisions", ())
            baseline_source = "fresh stable topology"
        before = parse_circuit_bytes(baseline_blob, legacy_fallback=False)
        validate_layout(graph, before)
        case_root = root / name
        records, panels = {}, []
        for level, stage in zip(MacroLevel, STAGES):
            started = monotonic()
            print(f"  {level.name}", flush=True)
            folder = case_root / "variants" / level.name
            try:
                board, trace = run_macro_layout(graph, before, config, level, spacing=spacing)
                blob = _circuit_bytes(board) if trace["selected"] else baseline_blob
                board = parse_circuit_bytes(blob, legacy_fallback=False)
                validate_layout(graph, board)
                metrics = _emit(folder, graph, board, blob, trace)
                validation = {"readback": "pass", "drc": "pass", "lvs": "pass",
                              "finite_cycle_simulation": "not_run"}
                records[level.name] = {
                    "stage": stage, "metrics": metrics, "validation_status": validation,
                    "selected": trace["selected"], "completion": trace["completion"],
                    "board_signature": _board_hash(board), "netlist_signature": signature,
                    "seconds": monotonic() - started,
                }
                if level in {MacroLevel.A, MacroLevel.F}:
                    from verilog2tc.tc_layout_observatory import _build_stage
                    try:
                        _build_stage(graph, recognize(graph), config, board, {})
                        records[level.name]["legacy_postprocessing_input"] = {"status": "pass"}
                    except (AssertionError, RuntimeError, ValueError) as error:
                        records[level.name]["legacy_postprocessing_input"] = {
                            "status": "fail", "error": str(error),
                        }
                panels.append({"graph": graph, "board": board, "label": level.name})
            except (AssertionError, RuntimeError, ValueError, KeyError) as error:
                records[level.name] = {"stage": stage, "unavailable": str(error),
                                       "completion": "failed"}
        if args.verify:
            verify(case, {"_path": str(case_root), "variants": records}, args.cycles)
        if name == "wide":
            _special(graph, before, config, case_root, case, verify if args.verify else None, args.cycles)
        report = {"baseline": baseline_source, "netlist_signature": signature, "variants": records}
        _write(case_root / "report.json", report)
        summary[name] = report
        (case_root / "comparison.svg").write_text(render_contact_sheet(panels), encoding="utf-8")
        sections = []
        for level, item in records.items():
            folder = f"variants/{level}"
            links = " · ".join(f'<a href="{folder}/{relative}">{label}</a>' for relative, label in
                               (("circuit.data", "circuit.data"), ("macro_hierarchy.svg", "层次"),
                                ("macro_boundary_ports.svg", "边界"), ("macro_internal_routes.svg", "内部线路"),
                                ("macro_external_routes.svg", "父级线路"), ("macro_variants.json", "候选"),
                                ("routing_budget_report.json", "预算"), ("macro_conflicts.svg", "失败"),
                                ("macro_shared_skeleton.svg", "共享骨架")))
            sections.append(f'<section><h2>{level} {escape(item["completion"])}</h2>'
                            f'<p>{links}</p><img src="{folder}/preview.svg"></section>')
        (case_root / "index.html").write_text(
            f'<!doctype html><meta charset="utf-8"><title>{escape(name)}</title><h1>{escape(name)}</h1>'
            '<p><a href="report.json">数据</a> · <a href="comparison.svg">板面对照</a></p>'
            + "".join(sections), encoding="utf-8",
        )
    _write(root / "summary.json", summary)
    _write(root / "comparison.json", {name: {stage: item.get("metrics", {}).get("readback")
                                             for stage, item in report["variants"].items()}
                                     for name, report in summary.items()})
    _write(root / "acceptance.json", {name: {stage: item.get("validation_status")
                                             for stage, item in report["variants"].items()}
                                     for name, report in summary.items()})
    links = "".join(f'<li><a href="{escape(name)}/index.html">{escape(name)}</a></li>'
                    for name in summary)
    (root / "index.html").write_text('<!doctype html><meta charset="utf-8"><title>Stage 3 A–F</title>'
                                    '<h1>Stage 3 A–F</h1><a href="summary.json">验证与指标</a><ul>'
                                    + links + '</ul>', encoding="utf-8")
    return 0
