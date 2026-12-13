"""Stage 4.5 A–H and explicit production-preview acceptance."""

from hashlib import sha256
from html import escape
import json
from pathlib import Path
from time import monotonic

from tools.feedback_fixtures import mixed_cases, routed_corridor_change
from tools.macro_observatory import CASES, _board_hash, _line, _write
from tools.skeleton_observatory import _peak_rss, _space_view
from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_congestion import analyze_congestion, congestion_svg, congestion_summary
from verilog2tc.tc_layout_feedback import FeedbackLevel, run_feedback
from verilog2tc.tc_layout_quality import measure_physical_layout, _net_geometries
from verilog2tc.tc_layout_quality_report import _circuit_bytes
from verilog2tc.tc_quality_preview import render_contact_sheet, render_preview
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_validation import validate_layout


ROOT = Path(__file__).resolve().parents[1]
STAGE25 = ROOT / "out/layout-quality/stage25-final"
STAGE4 = ROOT / "out/layout-quality/stage4-final"


def _digest(value):
    return sha256(value).hexdigest()


def _reflect_roles(graph, board, hypergraph):
    families = {"shared_operand": 0, "result_convergence": 0, "control": 0}
    reported = set()
    geometry = _net_geometries(graph, board)
    for edge in hypergraph:
        net = edge["net_id"]
        if net in reported:
            continue
        length = geometry[net].length
        roles = set(edge["roles"])
        if "shared_operand" in roles:
            families["shared_operand"] += length
        if "result_convergence" in roles:
            families["result_convergence"] += length
        if roles & {"clock", "reset", "control", "enable", "selector"}:
            families["control"] += length
        reported.add(net)
    families["top_level_macro_wire_length"] = sum(
        geometry[edge["net_id"]].length for edge in hypergraph if edge["scope"] == "circuit"
    )
    families["neg_add"] = {
        identity: {"length": net_geometry.length, "turns": net_geometry.turns}
        for identity, net_geometry in geometry.items()
        if graph.nodes[identity]["kind"] == "neg"
        and any(node["kind"] == "add" and identity in node["inputs"] for node in graph.nodes)
    }
    return families


def _freeze(root, name, graph, signature):
    sources = [("production-baseline", STAGE25, "E"), ("stage4-baseline", STAGE4, "H")]
    snapshots = {}
    for label, parent, stage in sources:
        case = parent / name
        report = json.loads((case / "report.json").read_text(encoding="utf-8"))
        if report["netlist_signature"] != signature:
            raise ValueError(f"Frozen physical netlist no longer matches {name}")
        original = case / "variants" / stage / "circuit.data"
        blob = original.read_bytes()
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        validate_layout(graph, board)
        folder = root / label / name
        folder.mkdir(parents=True, exist_ok=True)
        snapshot = folder / "circuit.data"
        if snapshot.exists() and snapshot.read_bytes() != blob:
            raise ValueError(f"Freeze differs from prior Stage 4.5 snapshot for {name}")
        snapshot.write_bytes(blob)
        source_record = report["variants"][stage]
        _write(folder / "baseline.json", {
            "source": str(original), "netlist_signature": signature,
            "byte_signature": _digest(blob), "board_signature": _board_hash(board),
            "metrics": measure_physical_layout(graph, board),
            "budget": source_record.get("budget", {"status": "not_recorded_in_baseline_report"}),
            "status": source_record.get("completion", source_record.get("topology_completion")),
            "source_record": source_record,
        })
        (folder / "preview.svg").write_text(render_preview(graph, board, title=label), encoding="utf-8")
        snapshots[label] = board, blob
    return snapshots


def _render_feedback_views(preview, folder, trace):
    planned, realized, replaced, channels, affected, access, critical = [], [], [], [], [], [], []
    for record in trace["skeleton_lifecycle"]:
        rail = record["planning_geometry"]
        points = [(rail["lane"], along) if rail["vertical"] else (along, rail["lane"])
                  for along in (rail["start"], rail["end"])]
        planned.append(_line(points, "#e69f00", f'planned net {record["net_id"]}'))
        if record["state"] == "READBACK_VERIFIED":
            track = record["track"]
            realized.append(_line(track["retained_span"] or (track["start"],track["end"]),
                                  "#009e73", f'verified net {record["net_id"]}'))
        elif record["state"] in {"REPLACED", "REJECTED", "FALLBACK"}:
            replaced.append(_line(points, "#d55e00", record["state"]))
    for item in trace["channels"]:
        normal = (item["low"], item["high"])
        left, right = normal if item["axis"] == 0 else item["along"]
        top, bottom = item["along"] if item["axis"] == 0 else normal
        evidence = next(entry for entry in trace["demand"] if entry["channel_id"] == item["id"])
        color = "#d55e00" if evidence["overflow"] else "#e69f00" if evidence["contraction"] else "#009e73"
        channels.append(f'<rect x="{left}" y="{top}" width="{right-left+1}" height="{bottom-top+1}" '
                        f'fill="{color}" fill-opacity=".22"><title>{escape(item["id"])} '
                        f'{evidence["required_capacity"]}/{evidence["available_capacity"]}</title></rect>')
    for issue in trace["diagnostics"]:
        x,y=issue["point"]
        access.append(f'<circle cx="{x}" cy="{y}" r=".45" fill="#cc79a7"><title>{escape(issue["code"])}</title></circle>')
        for point in issue["committed_access_points"]:
            access.append(_line([(x, y), point], "#009e73", "committed terminal access"))
    for transaction in trace["transactions"]:
        if transaction.get("accepted"):
            for coord in transaction["moves"].values():
                x, y = coord
                affected.append(f'<circle cx="{x}" cy="{y}" r=".5" fill="#d55e00"/>')
    extents = {bound["axis"]: bound for bound in trace["critical_geometry"]}
    if extents:
        x0,x1=(edge["coordinate"] for edge in extents["x"]["bounds"])
        y0,y1=(edge["coordinate"] for edge in extents["y"]["bounds"])
        critical.append(_line([(x0,y0),(x1,y0),(x1,y1),(x0,y1),(x0,y0)],"#cc79a7","measured extents"))
    for name, contents in {"planning_skeleton":planned, "physical_skeleton":realized,
                           "replaced_skeleton":replaced, "channel_capacity":channels,
                           "pin_access":access, "geometry_changes":affected,
                           "critical_geometry":critical}.items():
        (folder / f"{name}.svg").write_text(preview.replace("</svg>", "".join(contents)+"</svg>"),
                                             encoding="utf-8")


def _emit(folder, graph, board, blob, trace, hypergraph):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "circuit.data").write_bytes(blob)
    preview = render_preview(graph, board, title=f'{graph.name} · Stage 4.5 {trace["level"]}')
    (folder / "preview.svg").write_text(preview, encoding="utf-8")
    _render_feedback_views(preview, folder, trace)
    for index, candidate in enumerate(trace["_validated_candidates"], 1):
        target = folder / "candidates" / f"{index:02d}"
        target.mkdir(parents=True, exist_ok=True)
        data = _circuit_bytes(candidate)
        decoded = parse_circuit_bytes(data, legacy_fallback=False)
        validate_layout(graph, decoded)
        (target / "circuit.data").write_bytes(data)
        (target / "preview.svg").write_text(render_preview(graph, decoded, title=f"candidate {index}"),
                                            encoding="utf-8")
    metrics = trace["metrics"] | trace["skeleton_metrics"] | _space_view(folder, graph, board)
    metrics.update(signal_lengths=_reflect_roles(graph, board, hypergraph))
    channels = {item["id"]: item for item in trace["channels"]}
    demand = [{
        **item,
        "axis": channels[item["channel_id"]]["axis"],
        "low": channels[item["channel_id"]]["low"],
        "high": channels[item["channel_id"]]["high"],
        "along": channels[item["channel_id"]]["along"],
    } for item in trace["demand"]]
    congestion = analyze_congestion(graph, board, demand=demand)
    metrics["congestion"] = congestion_summary(congestion)
    _write(folder/"congestion_heatmap.json", congestion)
    (folder/"congestion_heatmap.svg").write_text(congestion_svg(congestion), encoding="utf-8")
    logs = trace["transactions"]
    updated = {key: sum(str(item["id"]).startswith(key) for item in logs)
               for key in ("expand", "contract")}
    files = {
        "skeleton_lifecycle": trace["skeleton_lifecycle"],
        "physical_skeleton_validation": [entry["readback"] for entry in trace["skeleton_lifecycle"]],
        "skeleton_replacement_trace": [entry for entry in trace["skeleton_lifecycle"] if entry["state"] != "READBACK_VERIFIED"],
        "routing_demand_report": trace["demand"], "channel_capacity_report": trace["channels"],
        "channel_feedback_trace": {"attempts": updated, "transactions": logs},
        "spacing_scope_trace": [item["spacing"] for item in logs if item.get("spacing")],
        "geometry_update_trace": [item.get("moves", {}) for item in logs],
        "pin_access_diagnostics": trace["diagnostics"], "postprocessing_access_trace": trace["postprocessing"],
        "critical_geometry_report": trace["critical_geometry"], "joint_transaction_trace": logs,
        "adaptive_candidate_selection": {"selected": trace["selected"], "status": trace["completion"],
                                         "best_candidate_id": trace["best_candidate_id"]},
        "routing_budget_report": trace["budget"] | {"peak_process_rss_bytes": _peak_rss()},
        "metrics": metrics,
    }
    for key, value in files.items():
        _write(folder / f"{key}.json", value)
    return metrics


def _synthetics(root, config):
    report = {}
    for roomy in (False, True):
        graph, previous, result, record = routed_corridor_change(config, roomy=roomy)
        folder = root / "synthetic-channel-tests" / ("contraction" if roomy else "expansion")
        folder.mkdir(parents=True, exist_ok=True)
        for stage, board in (("before", previous), ("after", result)):
            if board is None:
                continue
            target = folder / stage
            target.mkdir(exist_ok=True)
            blob = _circuit_bytes(board)
            read = parse_circuit_bytes(blob, legacy_fallback=False)
            validate_layout(graph, read)
            (target / "circuit.data").write_bytes(blob)
            (target / "preview.svg").write_text(render_preview(graph, read, title=stage), encoding="utf-8")
        _write(folder / "report.json", record)
        report[folder.name] = {"validated": result is not None, "rolled_back": record["rolled_back"]}
    graph, previous, changed, rollback = routed_corridor_change(config, allowance=0)
    assert changed is None and rollback["rolled_back"]
    folder = root / "synthetic-channel-tests" / "budget_rollback"
    folder.mkdir(parents=True, exist_ok=True)
    _write(folder / "report.json", rollback)
    data = _circuit_bytes(previous)
    board = parse_circuit_bytes(data, legacy_fallback=False)
    validate_layout(graph, board)
    (folder / "circuit.data").write_bytes(data)
    (folder / "preview.svg").write_text(render_preview(graph, board, title="retained board after budget exhaustion"),
                                         encoding="utf-8")
    report["budget_rollback"] = {"validated": True, "rolled_back": True}
    return report


def _write_promotion(folder, graph, blob, stats):
    folder.mkdir(parents=True, exist_ok=True)
    board = parse_circuit_bytes(blob, legacy_fallback=False)
    validate_layout(graph, board)
    (folder / "circuit.data").write_bytes(blob)
    (folder / "preview.svg").write_text(render_preview(graph, board, title="production opt-in"), encoding="utf-8")
    row = {"status": stats["adaptive_topology"]["status"], "policy": stats["adaptive_topology"],
           "board_signature": _board_hash(board), "metrics": measure_physical_layout(graph, board),
           "validation_status": {"drc":"pass", "lvs":"pass", "readback":"pass", "finite_cycle_simulation":"not_run"}}
    _write(folder / "report.json", row)
    return row


def promotion_comparisons(root, summary, production, load_case):
    """Assemble real readback panels; layout decisions remain in product code."""
    cases = []
    for name in summary:
        if name not in production:
            continue
        graph = load_case(name)["graph"]
        folder = root / "promotion" / name
        entries = (
            ("Stage 2.5 E", root/"production-baseline"/name/"circuit.data"),
            ("opt-in production", folder/"variants"/"opt_in"/"circuit.data"),
            ("Stage 4 H", root/"stage4-baseline"/name/"circuit.data"),
            ("Stage 4.5 H", root/name/"variants"/"H"/"circuit.data"),
        )
        panels = [{"graph": graph, "board": parse_circuit_bytes(path.read_bytes(), legacy_fallback=False),
                   "label": label} for label, path in entries]
        (folder/"comparison.svg").write_text(render_contact_sheet(panels), encoding="utf-8")
        cases.append(f'<li><a href="{escape(name)}/comparison.svg">{escape(name)}</a> · '
                     f'<a href="{escape(name)}/variants/opt_in/circuit.data">游戏实物</a></li>')
    (root/"promotion"/"index.html").write_text(
        '<!doctype html><meta charset="utf-8"><h1>生产晋升预览</h1>'
        '<a href="decision.json">晋升记录</a><ul>'+"".join(cases)+"</ul>", encoding="utf-8",
    )


def run_matrix(args, config, load_case, verify):
    root = Path(args.output)
    root.mkdir(parents=True, exist_ok=True)
    synthetics = _synthetics(root, config)
    summary, production = {}, {}
    for name in args.case or CASES:
        print(f"[Stage 4.5] {name}", flush=True)
        case = load_case(name)
        graph = case["graph"]
        signature = _digest(json.dumps(graph.nodes, sort_keys=True).encode())
        frozen = _freeze(root, name, graph, signature)
        baseline, blob = frozen["stage4-baseline"]
        previous, prior = baseline, None
        stage4 = STAGE4 / name / "variants" / "H"
        old_trace = json.loads((stage4 / "joint_optimization_trace.json").read_text(encoding="utf-8"))
        records, panels = {}, []
        case_dir = root / name
        for level in FeedbackLevel:
            print(f"  {level.name}", flush=True)
            folder = case_dir / "variants" / level.name
            try:
                board, trace = run_feedback(graph, baseline, previous, config, level,
                                            prior=prior, stage4_trace=old_trace, retain_candidates=True)
                next_blob = _circuit_bytes(board) if trace["selected"] else blob
                verified = parse_circuit_bytes(next_blob, legacy_fallback=False)
                validate_layout(graph, verified)
                if not trace["joint_readback_access"]:
                    raise ValueError("Joint pin access absent in physical readback")
                metrics = _emit(folder, graph, verified, next_blob, trace, old_trace["hypergraph"])
                records[level.name] = {
                    "completion": trace["completion"], "selected": trace["selected"],
                    "best_candidate_id": trace["best_candidate_id"], "metrics": metrics,
                    "netlist_signature": signature, "board_signature": _board_hash(verified),
                    "validation_status": {"drc":"pass", "lvs":"pass", "readback":"pass",
                                          "finite_cycle_simulation":"not_run"},
                }
                panels.append({"graph":graph, "board":verified, "label":level.name})
                previous, prior, blob = verified, trace, next_blob
            except (ValueError, AssertionError, KeyError, RuntimeError) as error:
                records[level.name] = {"unavailable": str(error), "completion": "failed"}
        if args.verify:
            verify(case, {"_path": str(case_dir), "variants": records}, args.cycles)
        if args.feedback_promotion:
            started = monotonic()
            candidate, stats = route_and_emit(graph, config=config, layout="topology",
                                              topology_feedback=True, verbose=False)
            folder = root / "promotion" / name / "variants" / "opt_in"
            item = _write_promotion(folder, graph, candidate, stats)
            item["elapsed_including_stable_seconds"] = monotonic()-started
            item["frozen_production_metrics"] = measure_physical_layout(graph, frozen["production-baseline"][0])
            item["frozen_stage4_metrics"] = records["A"]["metrics"]
            item["stage45_h_metrics"] = records["H"]["metrics"]
            item["quality_axes_vs_frozen_stage4"] = {
                key: item["metrics"][key]-item["frozen_stage4_metrics"][key] for key in (
                    "full_circuit_bbox_area", "physical_wire_length", "wire_turns", "nonconnected_crossings",
                )
            }
            if args.verify:
                verify(case, {"_path": str(root/"promotion"/name), "variants":{"opt_in":item}}, args.cycles)
            production[name] = item
            _write(folder / "report.json", item)
        result = {"variants": records, "netlist_signature": signature}
        summary[name] = result
        _write(case_dir / "report.json", result)
        (case_dir / "comparison.svg").write_text(render_contact_sheet(panels), encoding="utf-8")
        links = "".join(
            f'<section><h2>{stage} {escape(row["completion"])}</h2><p>'
            f'<a href="variants/{stage}/circuit.data">实物</a> · '
            f'<a href="variants/{stage}/skeleton_lifecycle.json">骨架</a> · '
            f'<a href="variants/{stage}/channel_capacity.svg">通道</a> · '
            f'<a href="variants/{stage}/congestion_heatmap.svg">拥塞</a> · '
            f'<a href="variants/{stage}/joint_transaction_trace.json">事务</a></p>'
            f'<img src="variants/{stage}/preview.svg" style="max-width:100%"></section>'
            for stage,row in records.items()
        )
        (case_dir / "index.html").write_text(
            f'<!doctype html><meta charset="utf-8"><h1>{escape(name)} A–H</h1>'
            '<a href="comparison.svg">读回对照</a> · <a href="report.json">数据</a>'
            + links, encoding="utf-8",
        )
    if args.feedback_promotion:
        for graph in mixed_cases():
            candidate, stats = route_and_emit(graph, config=config, layout="topology",
                                              topology_feedback=True, verbose=False)
            production[graph.name] = _write_promotion(
                root/"promotion"/graph.name/"variants"/"opt_in",graph,candidate,stats,
            )
    _write(root/"summary.json", summary)
    _write(root/"comparison.json", {name:{stage:v.get("metrics") for stage,v in row["variants"].items()}
                                    for name,row in summary.items()})
    _write(root/"acceptance.json", {"synthetic": synthetics,
                                   "cases": {name:{stage:v.get("validation_status")
                                                   for stage,v in row["variants"].items()}
                                             for name,row in summary.items()}})
    directory = root/"promotion"
    directory.mkdir(exist_ok=True)
    _write(directory/"decision.json", {
        "promotion_ready": False,
        "promotion_blockers": ["game_visual_review_pending", "explicit_confirmation_pending",
                               "matched_runtime_review_pending"],
        "recommended_default_strategy": "retain_stage25_e",
        "production_baseline_comparison": production,
    })
    promotion_comparisons(root, summary, production, load_case)
    index = '<!doctype html><meta charset="utf-8"><h1>Stage 4.5 A–H</h1>'
    links = '<a href="summary.json">指标</a> · <a href="promotion/index.html">晋升预览</a>'
    (root/"index.html").write_text(index+links+"<ul>"+"".join(
        f'<li><a href="{escape(name)}/index.html">{escape(name)}</a></li>' for name in summary
    )+"</ul>", encoding="utf-8")
    return 0
