"""Issue ranking and standalone HTML/JSON report generation."""

from __future__ import annotations

from collections import defaultdict
from html import escape
import json
from pathlib import Path

from .tc_binary import build_custom_component_header, serialize_circuit_v16
from .tc_layout_quality import measure_networks
from .tc_quality_preview import (
    board_bounds,
    render_contact_sheet,
    render_game_style,
    render_preview,
    render_role_map,
)
from .tc_spacing_observation import classify_layout_space, render_spacing_map
from .tc_structure import AUXILIARY


def _issue(kind, severity, diagnosis, *, net_ids=(), component_ids=(), bounds=None, details=None):
    return {
        "kind": kind,
        "severity": severity,
        "diagnosis": diagnosis,
        "net_ids": list(net_ids),
        "component_ids": list(component_ids),
        "bounds": list(bounds) if bounds else None,
        "details": details or {},
    }


def _net_bounds(row):
    points = [row["driver"], *row["sinks"]]
    xs, ys = zip(*points)
    return min(xs)-2, min(ys)-2, max(xs)+2, max(ys)+2


def _crossing_hotspots(board, bucket=25):
    horizontal, vertical = {}, {}
    for index, wire in enumerate(board["wires"]):
        for start, end in zip(wire["points"], wire["points"][1:]):
            dx = (end[0] > start[0]) - (end[0] < start[0])
            dy = (end[1] > start[1]) - (end[1] < start[1])
            for step in range(abs(end[0]-start[0]) + abs(end[1]-start[1])):
                point = start[0] + step*dx, start[1] + step*dy
                (horizontal if dy == 0 else vertical)[point] = index
    counts = defaultdict(list)
    for point in horizontal.keys() & vertical.keys():
        if horizontal[point] != vertical[point]:
            counts[(point[0]//bucket*bucket, point[1]//bucket*bucket)].append(point)
    return counts


def build_quality_issues(graph, report, *, spacing_observations=None) -> list[dict]:
    variants = report.get("variants", {})
    primary_name = next((
        name for name in ("topology_2d", "topology_local", "topology", "semantic")
        if name in variants and variants[name].get("_board") is not None
        and not variants[name].get("unavailable")
    ), None)
    if primary_name is None:
        return []
    variant = variants[primary_name]
    board = variant["_board"]
    nets = measure_networks(graph, board)
    issues = []
    two = [row for row in nets.values() if row["two_terminal"]]
    if two:
        row = max(two, key=lambda item: (item["physical_length"], item["net"]))
        issues.append(_issue(
            "longest_point_to_point", 3,
            f"net {row['net']} is the longest two-terminal connection",
            net_ids=[row["net"]],
            bounds=_net_bounds(row),
            details={
                "physical_length": row["physical_length"],
                "pin_distance": row["pin_distances"][0],
            },
        ))
        issues[-1]["variant"] = primary_name
        detour = max(
            (item for item in two if item["detour"] is not None),
            key=lambda item: (item["detour"], item["net"]),
            default=None,
        )
        if detour is not None and detour["detour"] > 0:
            issues.append(_issue(
                "highest_detour", 3,
                f"net {detour['net']} has the highest routing detour",
                net_ids=[detour["net"]],
                bounds=_net_bounds(detour),
                details={"detour": detour["detour"]},
            ))
            issues[-1]["variant"] = primary_name
    aux = [
        row for row in nets.values()
        if row["source_kind"] in AUXILIARY and row["pin_distances"]
    ]
    if aux:
        row = max(
            aux,
            key=lambda item: (max(item["pin_distances"], default=0), item["net"]),
        )
        issues.append(_issue(
            "farthest_auxiliary", 2,
            f"auxiliary {row['source_kind']} net {row['net']} is far from its consumer",
            net_ids=[row["net"]],
            component_ids=[row["net"]],
            bounds=_net_bounds(row),
            details={"service_distance": max(row["pin_distances"], default=0)},
        ))
        issues[-1]["variant"] = primary_name
    skeleton = variant.get("skeleton_status", {}).get("nets", {})
    accesses = [
        (max(entry.get("branch_access_lengths", [0]) or [0]), net_id, entry)
        for net_id, entry in skeleton.items()
    ]
    if accesses:
        distance, net_id, entry = max(accesses)
        if distance > 0:
            issues.append(_issue(
                "longest_skeleton_access", 2,
                f"skeleton net {net_id} has the longest branch access",
                net_ids=[int(net_id)],
                bounds=board_bounds(graph, board),
                details={"branch_access_length": distance},
            ))
            issues[-1]["variant"] = primary_name
    counts = _crossing_hotspots(board)
    if counts:
        origin, points = max(counts.items(), key=lambda item: (len(item[1]), item[0]))
        issues.append(_issue(
            "crossing_hotspot", 2,
            "crossings concentrate in one local bucket",
            component_ids=[],
            bounds=(origin[0], origin[1], origin[0]+24, origin[1]+24),
            details={"crossing_count": len(points)},
        ))
        issues[-1]["variant"] = primary_name
    if spacing_observations:
        observation = (
            spacing_observations.get(primary_name)
            if primary_name in spacing_observations
            else spacing_observations
        )
        invalid = observation.get("classes", {}).get(
            "invalid_empty", observation.get("invalid_empty", ())
        )
        if invalid:
            if len(invalid) == 1 and len(invalid[0]) == 4:
                box = tuple(invalid[0])
                count = 1
            else:
                points = [tuple(point) for point in invalid]
                xs, ys = zip(*points)
                box = min(xs), min(ys), max(xs), max(ys)
                count = len(points)
            issues.append(_issue(
                "invalid_empty", 2,
                "large empty space has no identified clearance or routing purpose",
                bounds=box,
                details={"cell_count": count},
            ))
            issues[-1]["variant"] = primary_name
    issues.sort(key=lambda item: (-item["severity"], item["kind"]))
    return issues


def _public(value):
    if isinstance(value, dict):
        return {
            key: _public(item) for key, item in value.items()
            if not str(key).startswith("_")
        }
    if isinstance(value, (list, tuple)):
        return [_public(item) for item in value]
    return value


def _circuit_bytes(board):
    header = build_custom_component_header(
        board.get("custom_id", 0),
        board.get("description", "layout quality readback"),
        board.get("dependencies", ()),
    )
    return serialize_circuit_v16(header, board["components"], board["wires"])


def write_quality_report(directory: Path, graph, report) -> None:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    graph_name = getattr(graph, "name", "unavailable")
    spacing_observations = {}
    panels = []
    order = report.get("summary", {}).get("variant_order", list(report["variants"]))
    for name in order:
        variant = report["variants"].get(name)
        if not variant or variant.get("_board") is None:
            continue
        board = variant["_board"]
        debug = variant.get("_debug", {})
        recognition = debug.get("recognition")
        folder = directory / "variants" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "preview.svg").write_text(
            render_preview(graph, board, title=f"{graph_name} / {name}"),
            encoding="utf-8",
        )
        (folder / "role_colored.svg").write_text(
            render_role_map(graph, board, title=f"{graph_name} / {name}"),
            encoding="utf-8",
        )
        (folder / "game_style.svg").write_text(
            render_game_style(graph, board, title=f"{graph_name} / {name}"),
            encoding="utf-8",
        )
        (folder / "circuit.data").write_bytes(_circuit_bytes(board))
        spacing = debug.get("topology", {}).get("spacing")
        observation = classify_layout_space(
            graph, board, spacing=spacing, recognition=recognition,
        )
        spacing_observations[name] = observation
        (folder / "spacing_map.svg").write_text(
            render_spacing_map(observation), encoding="utf-8"
        )
        panels.append({
            "label": f"{name}: {variant.get('topology_completion', 'unavailable')}",
            "graph": graph,
            "board": board,
        })

    comparison = render_contact_sheet(panels, title=f"{graph_name} comparison")
    (directory / "comparison.svg").write_text(comparison, encoding="utf-8")
    (directory / "overview.svg").write_text(comparison, encoding="utf-8")
    issues = report.get("issues") or build_quality_issues(
        graph, report, spacing_observations=spacing_observations,
    )
    report["issues"] = issues
    issue_folder = directory / "issues"
    issue_folder.mkdir(exist_ok=True)
    for index, issue in enumerate(issues):
        if issue.get("bounds"):
            filename = f"{index:02d}_{issue['kind']}.svg"
            (issue_folder / filename).write_text(
                render_preview(
                    graph,
                    report["variants"][issue.get("variant", order[0])]["_board"],
                    title=issue["diagnosis"],
                    bounds=tuple(issue["bounds"]),
                    styling="game",
                ),
                encoding="utf-8",
            )
            issue["artifact"] = f"issues/{filename}"
    public = _public(report)
    (directory / "report.json").write_text(
        json.dumps(public, indent=2) + "\n", encoding="utf-8"
    )
    rows = []
    for name in order:
        variant = public["variants"].get(name, {})
        metrics = variant.get("metrics") or {}
        rows.append(
            "<tr>"
            f"<td>{escape(name)}</td>"
            f"<td>{escape(str(variant.get('actual_placement_strategy')))}</td>"
            f"<td>{escape(str(variant.get('actual_routing_strategy')))}</td>"
            f"<td>{escape(str(variant.get('topology_completion')))}</td>"
            f"<td>{escape(str(variant.get('failure_stage')))}</td>"
            f"<td>{escape(str(metrics.get('full_circuit_bbox_area')))}</td>"
            f"<td>{escape(str(metrics.get('physical_wire_length')))}</td>"
            f"<td>{escape(str(metrics.get('wire_turns')))}</td>"
            f"<td>{escape(str(metrics.get('nonconnected_crossings')))}</td>"
            f"<td>{escape(str(variant.get('cumulative_seconds')))}</td>"
            "</tr>"
        )
    issue_rows = "".join(
        f'<li><b>{escape(issue["kind"])}</b>: {escape(issue["diagnosis"])} '
        + (f'<a href="{escape(issue["artifact"])}">zoom</a>' if issue.get("artifact") else "")
        + "</li>"
        for issue in issues
    )
    html = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>{escape(graph_name)} layout quality</title>
<style>
body{{font:14px system-ui;margin:24px;color:#222}} table{{border-collapse:collapse}}
td,th{{border:1px solid #ccc;padding:6px 9px}} img{{max-width:100%;height:auto}}
.grid{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}}
</style></head><body>
<h1>{escape(graph_name)} layout quality</h1>
<p>Finite-cycle checks are simulations, not formal equivalence proofs.</p>
<p><a href="comparison.svg">open common-scale comparison</a> ·
<a href="overview.svg">fit-to-view overview</a> · <a href="report.json">JSON</a></p>
<h2>Variants</h2><table><tr><th>variant</th><th>placement</th><th>routing</th>
<th>completion</th><th>failure stage</th><th>full area</th><th>physical length</th><th>turns</th>
<th>crossings</th><th>cumulative s</th></tr>{''.join(rows)}</table>
<h2>Issues</h2><ol>{issue_rows}</ol>
<h2>Common-scale comparison</h2><img src="comparison.svg" alt="layout comparison">
<div class="grid">{''.join(
    f'<figure><figcaption>{escape(name)}</figcaption>'
    f'<img src="variants/{escape(name)}/preview.svg"></figure>'
    for name in order if (directory / "variants" / name / "preview.svg").exists()
)}</div></body></html>"""
    (directory / "index.html").write_text(html, encoding="utf-8")
