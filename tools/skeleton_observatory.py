"""Observatory A–H experiment on frozen Stage 3 output."""

from html import escape
import hashlib
import json
import os
from pathlib import Path

from tools.macro_observatory import CASES, _board_hash, _line, _overlays, _write
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_layout_invariants import validate_schematic
from verilog2tc.tc_layout_quality import _net_geometries, measure_physical_layout
from verilog2tc.tc_layout_quality_report import _circuit_bytes
from verilog2tc.tc_pin_access import replay_pin_access
from verilog2tc.tc_quality_preview import render_contact_sheet, render_preview
from verilog2tc.tc_skeleton_experiment import SkeletonLevel, _read_placement, run_skeleton_layout
from verilog2tc.tc_space_metrics import _largest_empty
from verilog2tc.tc_spacing_observation import classify_layout_space, render_spacing_map
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_validation import layout_components, validate_layout


def _peak_rss():
    if os.name != "nt":
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in ("peak", "current", "peak_paged", "current_paged",
                                                "peak_nonpaged", "current_nonpaged", "page", "peak_page")
        ]

    kernel = ctypes.WinDLL("kernel32")
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    psapi = ctypes.WinDLL("psapi")
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    return counters.peak if psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(counters),
                                                       counters.cb) else None


def _legacy_replay(graph, board):
    geometry = validate_layout(graph, board)
    components = layout_components(graph, board["components"])
    recognition = recognize(graph)
    positions, rotations, wires = _read_placement(graph, board)
    contract, diagnostics = replay_pin_access(graph, positions, rotations, wires)
    result = {}
    for label, kwargs in (("legacy", {}), ("unified", {"pin_contract": contract})):
        try:
            validate_schematic(graph, recognition, components, geometry.footprints, (1, 1), **kwargs)
            result[label] = {"status": "pass"}
        except (AssertionError, ValueError) as error:
            result[label] = {"status": "fail", "error": str(error)}
    return {**result, "diagnostics": diagnostics}


def _skeleton_views(graph, board, trace):
    actual = _net_geometries(graph, board)
    roles = {edge["net_id"]: edge["roles"] for edge in trace["hypergraph"]}
    committed, shared, convergence, control, tracks, channels = [], [], [], [], [], []
    for identity, geometry in actual.items():
        kinds = roles.get(identity, ())
        for edge in sorted(geometry.edges):
            if "shared_operand" in kinds:
                shared.append(_line(edge, "#0072b2", f"shared net {identity}"))
            if "result_convergence" in kinds:
                convergence.append(_line(edge, "#d55e00", f"convergence net {identity}"))
            if set(kinds) & {"clock", "reset", "control", "enable", "selector"}:
                control.append(_line(edge, "#cc79a7", f"control net {identity}"))
    for record in trace["tracks"]:
        if record["readback_retained"]:
            committed.append(_line(record["retained_span"], "#009e73", f"actual trunk {record['net']}"))
    selected = next((entry for entry in trace["candidates"] if entry["accepted"]), None)
    planned = []
    first_plan = trace["skeleton_sets"][0] if trace["skeleton_sets"] else ()
    for rail in selected["spine"] if selected else first_plan:
        if rail["vertical"]:
            points = [(rail["lane"], along) for along in (rail["start"], rail["end"])]
        else:
            points = [(along, rail["lane"]) for along in (rail["start"], rail["end"])]
        planned.append(_line(points, "#e69f00", f"planned only net {rail['net_id']}"))
    if selected:
        for channel in selected.get("channels", ()):
            left, top, right, bottom = channel["bounds"]
            channels.append(
                f'<rect x="{left}" y="{top}" width="{right-left+1}" height="{bottom-top+1}" '
                f'fill="#e69f00" fill-opacity=".14"><title>{escape(channel["id"])} '
                f'{channel["reserved"]}/{len(channel["tracks"])} lanes; overflow '
                f'{len(channel["overflow"])}</title></rect>'
            )
            for net, lane in channel["mapping"]:
                points = [(lane, top), (lane, bottom)] if channel["vertical"] else [(left, lane), (right, lane)]
                tracks.append(_line(points, "#e69f00", f"reserved net {net}"))
    return {
        "skeleton_geometry": committed, "skeleton_candidate_geometry": planned,
        "shared_signal_routes": shared, "result_convergence_routes": convergence,
        "control_routes": control, "ordered_tracks": tracks+committed, "channel_capacity": channels,
    }


def _space_view(folder, graph, board):
    observation = classify_layout_space(graph, board, recognition=recognize(graph))
    left, top, right, bottom = observation["bounds"]
    empty = {tuple(point) for point in observation["classes"]["invalid_empty"]}
    complement = {(x, y) for x in range(left, right+1) for y in range(top, bottom+1)
                  if (x, y) not in empty}
    measured = {
        "invalid_empty_area": len(empty),
        "largest_invalid_empty_rectangle": _largest_empty(complement, observation["bounds"]),
    }
    (folder / "empty_space.svg").write_text(render_spacing_map(observation), encoding="utf-8")
    return measured


def _emit(folder, graph, board, blob, trace):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "circuit.data").write_bytes(blob)
    preview = render_preview(graph, board, title=f'{graph.name} · Stage 4 {trace["level"]}')
    (folder / "preview.svg").write_text(preview, encoding="utf-8")
    overlays = _overlays(graph, board, trace)
    overlays["inter_macro_routes"] = overlays["macro_external_routes"]
    for name, elements in (overlays | _skeleton_views(graph, board, trace)).items():
        (folder / f"{name}.svg").write_text(
            preview.replace("</svg>", "".join(elements) + "</svg>"), encoding="utf-8",
        )
    metrics = {"readback": measure_physical_layout(graph, board), **trace["metrics"],
               **_space_view(folder, graph, board)}
    files = {
        "macro_hypergraph": trace["hypergraph"], "macro_hierarchy": trace["hierarchy"],
        "skeleton_plan": trace["tracks"], "skeleton_candidates": trace["skeleton_sets"],
        "macro_placement_candidates": trace["candidates"], "macro_order_trace": [
            {"id": item["id"], "moves": item["moves"], "estimated_order_inversions": item["estimate"][1]}
            for item in trace["candidates"]
        ],
        "boundary_access": trace["boundary_access"], "pin_escape_diagnostics": trace["pin_diagnostics"],
        "routing_channels": {candidate["id"]: candidate.get("channels", ()) for candidate in trace["candidates"]},
        "joint_optimization_trace": trace, "parent_candidate_comparison": trace["candidates"],
        "critical_constraints": trace["critical_constraints"],
        "routing_budget_report": {**trace["budget"], "peak_process_rss_bytes": _peak_rss(),
                                  "peak_rss_scope": "experiment process to this point"},
        "flatten_validation": trace["flatten"], "metrics": metrics,
    }
    for key, value in files.items():
        _write(folder / f"{key}.json", value)
    return metrics


def _wide_report(graph, boards, records):
    from verilog2tc.tc_topology import analyze_nets
    nets = analyze_nets(graph)
    neg = [net.id for net in nets.values() if graph.nodes[net.driver.node]["kind"] == "neg"
           and len(net.sinks) == 1 and graph.nodes[net.sinks[0].node]["kind"] == "add"]
    data = {}
    for level, board in boards.items():
        physical = _net_geometries(graph, board)
        data[level] = {
            "neg_add": {net: {"wire_length": physical[net].length, "turns": physical[net].turns}
                        for net in neg},
            "outer_net_lengths": {
                net_id: geometry.length for net_id, geometry in physical.items()
                if len(nets[net_id].sinks) > 1 or any(
                    graph.nodes[pin.node]["kind"].startswith("mux_") for pin in nets[net_id].sinks
                )
            },
            "metrics": records[level]["metrics"], "selected": records[level]["selected"],
        }
    return data


def run_matrix(args, config, load_case, verify):
    root = Path(args.output)
    root.mkdir(parents=True, exist_ok=True)
    stage3 = Path(__file__).resolve().parents[1] / "out/layout-quality/stage3-final"
    summary = {}
    for name in args.case or CASES:
        case = load_case(name)
        graph = case["graph"]
        signature = hashlib.sha256(json.dumps(graph.nodes, sort_keys=True).encode()).hexdigest()
        source = stage3 / name / "variants/F/circuit.data"
        source_metadata = json.loads((stage3 / name / "report.json").read_text(encoding="utf-8"))
        if source_metadata["netlist_signature"] != signature:
            raise ValueError(f"Frozen Stage 3 physical netlist differs for {name}")
        blob = source.read_bytes()
        frozen = parse_circuit_bytes(blob, legacy_fallback=False)
        validate_layout(graph, frozen)
        carried = frozen
        previous_trace = None
        print(f"[Stage 4] {name}", flush=True)
        records, panels, boards = {}, [], {}
        case_dir = root / name
        for level in SkeletonLevel:
            print(f"  {level.name}", flush=True)
            folder = case_dir / "variants" / level.name
            try:
                board, trace = run_skeleton_layout(graph, frozen, carried, config, level,
                                                   previous_trace=previous_trace)
                candidate_blob = _circuit_bytes(board) if trace["selected"] else blob
                board = parse_circuit_bytes(candidate_blob, legacy_fallback=False)
                validate_layout(graph, board)
                if not trace["flatten"]["joint_readback_access"]:
                    raise ValueError("Readback lost joint access")
                metrics = _emit(folder, graph, board, candidate_blob, trace)
                records[level.name] = {
                    "selected": trace["selected"], "completion": trace["completion"], "metrics": metrics,
                    "board_signature": _board_hash(board), "netlist_signature": signature,
                    "validation_status": {"readback": "pass", "drc": "pass", "lvs": "pass",
                                          "finite_cycle_simulation": "not_run"},
                    "budget": trace["budget"],
                }
                if level in {SkeletonLevel.A, SkeletonLevel.B, SkeletonLevel.H}:
                    replay = _legacy_replay(graph, board)
                    _write(folder / "legacy_access_replay.json", replay)
                    records[level.name]["access_replay"] = {key: replay[key] for key in ("legacy","unified")}
                panels.append({"graph": graph, "board": board, "label": level.name})
                carried, previous_trace, blob = board, trace, candidate_blob
                boards[level.name] = board
            except (AssertionError, ValueError, RuntimeError, KeyError) as error:
                records[level.name] = {"unavailable": str(error), "completion": "failed"}
        if args.verify:
            verify(case, {"_path": str(case_dir), "variants": records}, args.cycles)
        report = {"baseline": str(source), "netlist_signature": signature, "variants": records}
        summary[name] = report
        _write(case_dir / "report.json", report)
        if name == "wide":
            _write(case_dir / "wide-signal-report.json", _wide_report(graph, boards, records))
        (case_dir / "comparison.svg").write_text(render_contact_sheet(panels), encoding="utf-8")
        rows = []
        for stage, record in records.items():
            prefix = f"variants/{stage}"
            links = " · ".join(f'<a href="{prefix}/{file}">{label}</a>' for file, label in (
                ("circuit.data", "circuit.data"), ("skeleton_candidate_geometry.svg", "规划骨架"),
                ("skeleton_geometry.svg", "实测主干"), ("ordered_tracks.svg", "轨道"),
                ("macro_hierarchy.svg", "Macro"), ("pin_escape_diagnostics.json", "引脚"),
                ("empty_space.svg", "空白"),
                ("parent_candidate_comparison.json", "候选"), ("routing_budget_report.json", "预算"),
            ))
            rows.append(f'<section><h2>{stage} {escape(record["completion"])}</h2><p>{links}</p>'
                        f'<img src="{prefix}/preview.svg" style="max-width:100%"></section>')
        (case_dir / "index.html").write_text(
            f'<!doctype html><meta charset="utf-8"><title>{escape(name)}</title><h1>{escape(name)}</h1>'
            '<p><a href="report.json">数据</a> · <a href="comparison.svg">整板对照</a></p>'
            + "".join(rows), encoding="utf-8",
        )
    _write(root / "summary.json", summary)
    _write(root / "comparison.json", {name: {stage: variant.get("metrics")
                                             for stage, variant in record["variants"].items()}
                                     for name, record in summary.items()})
    _write(root / "acceptance.json", {name: {stage: variant.get("validation_status")
                                             for stage, variant in record["variants"].items()}
                                     for name, record in summary.items()})
    (root / "index.html").write_text(
        '<!doctype html><meta charset="utf-8"><title>Stage 4 A–H</title><h1>Stage 4 A–H</h1>'
        '<a href="summary.json">验证与指标</a><ul>'
        + "".join(f'<li><a href="{escape(name)}/index.html">{escape(name)}</a></li>' for name in summary)
        + "</ul>", encoding="utf-8",
    )
    return 0
