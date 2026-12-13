"""Stage 2.5 experiment driven by Layout Quality Observatory readback."""

from dataclasses import asdict
import hashlib
from html import escape
import json
from pathlib import Path
import time

from verilog2tc.tc_affinity import AffinityLevel, build_affinity_plan
from verilog2tc.tc_affinity_placement import affinity_metrics, describe_groups
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_layout_observatory import _build_stage, _variant
from verilog2tc.tc_layout_quality import measure_physical_layout
from verilog2tc.tc_layout_quality_report import _circuit_bytes, write_quality_report
from verilog2tc.tc_local_geometry import optimize_local_geometry
from verilog2tc.tc_quality_preview import _wire_owners, render_preview
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology_layout import _locked_nodes
from verilog2tc.tc_validation import layout_components, validate_layout


def _signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _group_preview(graph, board, groups):
    preview = render_preview(graph, board, title=f"{graph.name} affinity groups")
    colors = ("#009e73", "#d55e00", "#0072b2", "#cc79a7", "#e69f00")
    overlay = []
    for index, group in enumerate(groups):
        for cells in group["footprints"].values():
            overlay.extend(
                f'<rect x="{x-.38}" y="{y-.38}" width=".76" height=".76" '
                f'fill="{colors[index % len(colors)]}" fill-opacity=".35">'
                f'<title>{escape(group["id"])}</title></rect>' for x, y in cells
            )
    return preview.replace("</svg>", "".join(overlay) + "</svg>")


def run_affinity_matrix(args, config, selected, *, load_case, verify, failed_variant,
                        classify_failure, write_json):
    directory = Path(args.output)
    overview = {}
    for name in selected:
        print(f"[affinity A–E] {name}", flush=True)
        case_dir = directory / name
        case_dir.mkdir(parents=True, exist_ok=True)
        try:
            case = load_case(name)
        except Exception as error:
            overview[name] = {"error": f"{type(error).__name__}: {error}"}
            continue
        graph = case["graph"]
        graph_signature = _signature(graph.nodes)
        config_signature = _signature(asdict(config))
        recognition = recognize(graph)
        ref_plan = build_affinity_plan(graph, recognition, AffinityLevel.E, _locked_nodes(recognition))
        variants = {}
        report = {
            "_path": str(case_dir),
            "netlist_signature": graph_signature,
            "config_signature": config_signature,
            "summary": {"variant_order": [level.name for level in AffinityLevel]},
            "variants": variants,
        }
        for level in AffinityLevel:
            started = time.monotonic()
            stage = level.name
            print(f"  {stage}", flush=True)
            debug = {}
            folder = case_dir / "variants" / stage
            folder.mkdir(parents=True, exist_ok=True)
            try:
                blob, stats = route_and_emit(
                    graph, layout="topology", config=config, debug=debug, verbose=False,
                    _affinity_level=level,
                )
                if _signature(graph.nodes) != graph_signature:
                    raise AssertionError("Physical netlist changed during affinity experiment")
                board = parse_circuit_bytes(blob)
                validate_layout(graph, board)
                topology = debug.get("topology", {})
                affinity = topology.get("affinity", {})
                elapsed = time.monotonic() - started
                variant = _variant(graph, board, stats, debug, requested="topology",
                                   stage_seconds=elapsed, cumulative=elapsed)
                variant.update(_board=board, _blob=blob, _debug=debug, physical_netlist_signature=graph_signature)
                components = layout_components(graph, board["components"])
                positions = {node: comp["pos"] for node, comp in enumerate(components)}
                rotations = {node: comp["rot"] for node, comp in enumerate(components)}
                wires = [{**wire, "net_id": owner} for owner, segments in _wire_owners(graph, board)
                         for wire in segments]
                readback = affinity_metrics(graph, ref_plan, positions, rotations, wires)
                for key, default in (("affinity_driven_candidate_count", 0),
                                     ("accepted_affinity_candidate_count", 0),
                                     ("initial_candidate_area", None),
                                     ("post_compaction_gain", None)):
                    readback[key] = affinity.get("metrics", {}).get(key, topology.get(key, default))
                variant["affinity_metrics"] = readback
                groups = describe_groups(graph, ref_plan, positions, rotations, [])
                (folder / "affinity-groups.svg").write_text(
                    _group_preview(graph, board, groups), encoding="utf-8",
                )
                write_json(folder / "affinity.json", {
                    "level": stage, "metrics": readback, "reference_groups": groups,
                    "active_groups": affinity.get("groups", []),
                    "candidate_records": affinity.get("candidates", []),
                    "stage2_candidates": topology.get("pattern_layout", {}),
                    "stage2_local_candidates": topology.get("local_pattern_layout", {}),
                })
                (folder / "circuit.data").write_bytes(blob)
                try:
                    snapshot = _build_stage(graph, recognition, config, board, debug)
                    variant["postprocessing_input"] = {"status": "pass"}
                    if stage in {"A", "E"} and name in {"chain", "counter", "bitops"}:
                        stages, post_trace = optimize_local_geometry(graph, recognition, snapshot, config)
                        post_results = {}
                        for post_name in ("local_reordering", "two_dimensional_compaction"):
                            post_blob = _circuit_bytes(stages[post_name].board)
                            post_board = parse_circuit_bytes(post_blob)
                            validate_layout(graph, post_board)
                            (folder / f"{post_name}.data").write_bytes(post_blob)
                            (folder / f"{post_name}.svg").write_text(
                                render_preview(graph, post_board, title=post_name), encoding="utf-8",
                            )
                            post_results[post_name] = measure_physical_layout(graph, post_board)
                        variant["postprocessing"] = {"status": "pass", "metrics": post_results}
                        write_json(folder / "postprocessing.json", post_trace)
                except (AssertionError, ValueError, RuntimeError) as error:
                    key = "postprocessing" if "postprocessing_input" in variant else "postprocessing_input"
                    variant[key] = {"status": "fail", "error": f"{type(error).__name__}: {error}"}
                variants[stage] = variant
            except Exception as error:
                variants[stage] = failed_variant(
                    "topology", classify_failure("topology", error),
                    f"{type(error).__name__}: {error}",
                )
        if args.verify:
            verify(case, report, args.cycles)
        write_quality_report(case_dir, graph, report)
        for stage, variant in variants.items():
            if "_blob" in variant:
                (case_dir / "variants" / stage / "circuit.data").write_bytes(variant["_blob"])
        overview[name] = {
            "report": f"{name}/index.html",
            "variants": {level: {key: value for key, value in variant.items()
                                if key in {"metrics", "affinity_metrics", "validation_status",
                                           "postprocessing_input", "postprocessing", "unavailable"}}
                         for level, variant in variants.items()},
        }
    write_json(directory / "summary.json", overview)
    links = "".join(f'<li><a href="{escape(name)}/index.html">{escape(name)}</a></li>'
                    if "report" in data else f"<li>{escape(name)} · {escape(data['error'])}</li>"
                    for name, data in overview.items())
    (directory / "index.html").write_text(
        f'<!doctype html><meta charset="utf-8"><title>Affinity A–E</title>'
        f'<h1>Affinity A–E</h1><p><a href="summary.json">Metrics and validation</a></p>'
        f'<ul>{links}</ul>', encoding="utf-8",
    )
    return 0

