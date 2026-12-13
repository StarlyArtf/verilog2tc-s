"""Machine-readable routing diagnostics and a standalone SVG preview."""

from dataclasses import asdict
from html import escape
import json
from pathlib import Path

from .tc_binary import build_nets
from .tc_area_report import analyze as analyze_area
from .tc_geometry import layout_footprint as footprint, transform
from .tc_ir import TCNetlist
from .tc_primitives import PIN_LAYOUT, TARGET, physical_width_limit
from .tc_provenance import validate_provenance


def _json(path: Path, data: dict):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _net_wires(board: dict, nets: dict) -> list[dict]:
    groups = build_nets(board["wires"])
    bindings = {point: group for group in groups for point in group["endpoints"]}
    routes = []
    for node, net in nets.items():
        c = board["components"][node]
        point = footprint(c["kind"], c["pos"], c["rot"]).output
        group = bindings[point]
        degree = {}
        for wire in group["wires"]:
            for p in (wire["start"], wire["end"]):
                degree[p] = degree.get(p, 0) + 1
        terminals = []
        for pin in (net.driver, *net.sinks):
            component = board["components"][pin.node]
            angle = component["rot"]
            shape = footprint(component["kind"], component["pos"], angle)
            terminals.append({"pin": asdict(pin), "direction": "output" if pin.index < 0 else "input",
                              "position": shape.output if pin.index < 0 else shape.inputs[pin.index],
                              "heading": transform(pin.heading, (0, 0), angle)})
        routes.append({"net": node, "role": net.role, "feedback": net.feedback,
                       "width": net.width, "aliases": net.names, "terminals": terminals,
                       "junctions": sorted(p for p, degree in degree.items() if degree >= 3),
                       "wires": group["wires"]})
    return routes


def _structure_data(item) -> dict:
    return {
        "id": item.id,
        "kind": item.kind,
        "nodes": list(item.nodes),
        "children": [_structure_data(child) for child in item.children],
        "internal_nets": list(item.internal_nets),
        "external_nets": list(item.external_nets),
        "boundary_ports": [list(port) for port in item.boundary_ports],
        "constraints": list(item.constraints),
        "mandatory_constraints": list(item.mandatory_constraints),
        "confidence": item.confidence,
        "provenance": item.provenance,
        "hints": item.hints,
    }


def _structure_graph(recognition, graph: TCNetlist) -> dict:
    def pin(value):
        return {
            "node": value.node,
            "index": value.index,
            "offset": list(value.offset),
            "role": value.role,
            "width": value.width,
            "name": value.name,
        }

    return {
        "nodes": [
            {
                "id": node["id"],
                "kind": node["kind"],
                "bits": node["bits"],
                "functional_role": recognition.roles.get(node["id"]),
                "out_bits": node["out_bits"],
                "inputs": list(node["inputs"]),
                "label": node["label"],
                "instance_path": list(graph.instance_paths.get(node["id"], ())),
                "provenance": graph.provenance.get(node["id"], {}),
            }
            for node in graph.nodes
        ],
        "nets": [
            {
                "id": net.id,
                "width": net.width,
                "driver": pin(net.driver),
                "sinks": [pin(value) for value in net.sinks],
                "names": list(net.names),
                "bits": [list(bit) for bit in net.bits],
                "role": net.role,
                "feedback": net.feedback,
                "high_fanout": net.high_fanout,
            }
            for net in recognition.nets.values()
        ],
        "structures": [_structure_data(item) for item in recognition.structures],
        "logical_buses": recognition.logical_buses,
        "port_bundles": {name: asdict(bundle) for name, bundle in graph.port_bundles.items()},
        "datapath": list(recognition.datapath),
        "control": list(recognition.control),
        "feedback": list(recognition.feedback),
        "fallback": recognition.fallback,
    }


def _placement_constraints(debug: dict, recognition) -> dict:
    floorplan = debug.get("trace", {}).get("floorplan")
    data = {
        "structures": [
            {"id": item.id, "kind": item.kind, "constraints": list(item.constraints),
             "boundary_ports": [list(port) for port in item.boundary_ports]}
            for item in recognition.structures
        ],
        "fallback": recognition.fallback,
    }
    if floorplan is not None:
        data.update({
            "slots": {str(node): list(position) for node, position in floorplan.slots.items()},
            "frames": {name: list(frame) for name, frame in floorplan.frames.items()},
            "column_gaps": {str(index): gap for index, gap in floorplan.column_gaps.items()},
            "row_gaps": {str(index): gap for index, gap in floorplan.row_gaps.items()},
            "equidistant_x": floorplan.equidistant_x,
            "equidistant_y": floorplan.equidistant_y,
            "guides": floorplan.guides,
            "invariants": [
                {
                    "structure_id": item.structure_id,
                    "kind": item.kind,
                    "name": item.name,
                    "mandatory": item.mandatory,
                    "passed": item.passed,
                    "value": item.value,
                    "reason": item.reason,
                }
                for item in floorplan.invariants
            ],
        })
    return data


def _preview(board: dict, routes: list[dict], debug: dict, graph: TCNetlist,
             *, semantic: bool = False) -> str:
    def e(value):
        return escape(str(value), quote=True)

    comps = board["components"]
    failed = [p for item in debug.get("rejected", []) for p in item.get("points", ())]
    schematic = debug.get("trace", {}).get("constructive", {})
    overlays = [(x, y) for x0, y0, x1, y1 in schematic.get("regions", {}).values()
                for x, y in ((x0, y0), (x1, y1))] if semantic else []
    positions = ([p for wire in board["wires"] for p in wire["points"]]
                 + [p for c in comps for p in footprint(c["kind"], c["pos"], c["rot"]).body]
                 + overlays + failed)
    left = min((p[0] for p in positions), default=0)
    top = min((p[1] for p in positions), default=0)
    width = max((p[0] for p in positions), default=20) - left + 32
    height = max((p[1] for p in positions), default=20) - top + 36
    margin = 16
    before = next((c for c in debug.get("candidates", []) if c["name"] != debug.get("selected")), None) if semantic else None
    comparison_height = 70 if before else 0
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height + comparison_height}">',
        f'<title>{e(graph.name)} · {e(debug.get("selected", "failed"))}</title>',
        f'<rect width="{width}" height="{height + comparison_height}" fill="#121a24"/>',
        '<style>text{font:7px monospace;fill:#dce9f6} .guide{stroke:#55708a;stroke-width:.35;opacity:.45}</style>',
        f'<text x="8" y="11">{e(graph.name)} · {e(debug.get("selected", "failed"))}</text>',
        f'<g transform="translate({margin-left} {margin+3-top})">',
    ]
    if semantic and schematic:
        for name, (x0, y0, x1, y1) in schematic["regions"].items():
            color = "#81bdbe" if "Boundary" in name else "#78a9da"
            out.append(f'<rect x="{x0-0.5}" y="{y0-0.5}" width="{x1-x0+1}" height="{y1-y0+1}" '
                       f'fill="{color}" fill-opacity=".08" stroke="{color}" stroke-width=".35">'
                       f'<title>{e(name)}</title></rect>')
            if "Boundary" in name:
                out.append(f'<text x="{x0}" y="{y0-2}">{e(name)}</text>')
        for track in schematic["tracks"]:
            x0, y0 = track["start"]
            x1, y1 = track["end"]
            color = "#eeab7a" if track["connected"] else "#b18b9e"
            out.append(f'<line x1="{x0}" y1="{y0}" x2="{x1}" y2="{y1}" stroke="{color}" '
                       f'stroke-width="1.4" stroke-opacity=".38" stroke-dasharray="2 1">'
                       f'<title>{e(track["kind"])} · net {track["net"]}</title></line>')
            if track["actual"]:
                (ax, ay), (bx, by) = track["actual"]
                out.append(f'<line x1="{ax}" y1="{ay}" x2="{bx}" y2="{by}" stroke="{color}" '
                           f'stroke-width="1.5" stroke-opacity=".6"><title>'
                           f'{e(track["kind"])} · net {track["net"]} · routed</title></line>')
    if semantic and debug.get("recognition") is not None and not schematic:
        colors = {
            "control_datapath": "#f0c15b", "functional_region": "#78aedb",
            "carry_chain": "#75d6b2", "bit_slice": "#8be1c4",
            "parallel_slice": "#a7cb8d", "barrel_shifter": "#8ba6e7",
            "mux_tree": "#d79de6", "tree": "#bca4dc", "chain": "#76c9de",
            "fanout": "#78bcdf", "fanin": "#8fb4df", "fork_join": "#d0a267",
            "register_bank": "#67c79a", "repeat": "#e2b46e",
            "feedback": "#ed8d76", "attach": "#a7b8c8",
        }
        for item in debug["recognition"].structures:
            if item.kind in ("primitive", "unstructured") or len(item.nodes) < 2:
                continue
            points = [comps[node]["pos"] for node in item.nodes]
            x0 = min(x for x, _ in points) - 2
            y0 = min(y for _, y in points) - 2
            x1 = max(x for x, _ in points) + 2
            y1 = max(y for _, y in points) + 2
            color = colors.get(item.kind, "#8ca0b5")
            detail = item.kind if len(item.nodes) >= 4 else ""
            out.append(
                f'<rect x="{x0}" y="{y0}" width="{x1-x0}" height="{y1-y0}" '
                f'fill="{color}" fill-opacity=".035" stroke="{color}" stroke-width=".35" '
                f'stroke-dasharray="1.2 .8"><title>{e(item.kind)}: {e(item.provenance)}</title></rect>'
            )
            if detail:
                out.append(f'<text x="{x0+1}" y="{y0+3}" fill="{color}">{e(detail)}</text>')
    for channel in debug.get("trace", {}).get("channels", []) if semantic else []:
        for slot in range(len(channel["tracks"])):
            at = channel["origin"] + slot * channel["pitch"]
            if channel["direction"] == "horizontal":
                segment = f'x1="{left}" x2="{left+width-32}" y1="{at}" y2="{at}"'
            else:
                segment = f'x1="{at}" x2="{at}" y1="{top}" y2="{top+height-36}"'
            out.append(f'<line class="guide" {segment}/>')
    module_bounds = (debug.get("metrics", {}).get("module_bounds") or {}) if semantic else {}
    for module, (x0, y0, x1, y1) in module_bounds.items():
        out.append(f'<rect x="{x0-2}" y="{y0-2}" width="{x1-x0+4}" height="{y1-y0+4}" '
                   f'fill="none" stroke="#609dd0" stroke-dasharray="3 2"><title>{e(module)}</title></rect>')
    for route in routes:
        roles = {"RESET": "#f3a558", "CLOCK": "#e299d4", "ENABLE": "#ac89e8",
                 "CONTROL": "#778bda", "ADDRESS": "#6ebdaa"}
        color = "#db926f" if route["feedback"] else roles.get(route["role"], "#5685a7")
        title = f'Net {route["net"]}, {route["role"]}, {route["width"]} bits, {", ".join(route["aliases"])}'
        out.append(f'<g id="net-{route["net"]}" fill="none" stroke="{color}" stroke-width=".55" opacity=".8">'
                   f'<title>{e(title)}</title>')
        for wire in route["wires"]:
            points = " ".join(f"{x},{y}" for x, y in wire["points"])
            out.append(f'<polyline points="{points}"/>')
        for x, y in route["junctions"]:
            out.append(f'<circle cx="{x}" cy="{y}" r=".65" fill="{color}" stroke="none"/>')
        out.append("</g>")
    for i, c in enumerate(comps):
        shape = footprint(c["kind"], c["pos"], c["rot"])
        label = c["user_label"] or c["kind"]
        role = graph.nodes[i]["kind"]
        color = {"cc_input": "#9ad5b2", "cc_output": "#ffc289"}.get(role, "#a0bad0")
        if shape.body:
            xs, ys = zip(*shape.body)
            out.append(f'<rect x="{min(xs)-.2}" y="{min(ys)-.2}" width="{max(xs)-min(xs)+.4}" '
                   f'height="{max(ys)-min(ys)+.4}" fill="{color}"><title>{e(label)} #{i}</title></rect>')
        if role in ("cc_input", "cc_output"):
            x, y = c["pos"]
            out.append(f'<text x="{x-2}" y="{y-3}" style="font-size:3px">{e(label)}</text>')
        for point, sign in [*((p, -1) for p in shape.inputs), (shape.output, 1)]:
            if point is not None:
                x, y = point
                dx, dy = transform((sign, 0), (0, 0), c["rot"])
                out.append(f'<line x1="{x}" y1="{y}" x2="{x+dx*.55}" y2="{y+dy*.55}" stroke="{color}" stroke-width=".55"/>')
    if not comps:
        for x, y in failed:
            out.append(f'<circle cx="{x}" cy="{y}" r="2" fill="none" stroke="#f68888"/>')
    out.append("</g>")
    if before:
        x = 8
        y = height + 10
        for name, placements in (
            (before["name"], before["positions"]),
            (debug["selected"], {i: c["pos"] for i, c in enumerate(comps)}),
        ):
            points = list(placements.values())
            if not points:
                continue
            minx, miny = min(p[0] for p in points), min(p[1] for p in points)
            zoom = min((width / 2 - 16) / max(1, max(p[0] for p in points)-minx),
                       42 / max(1, max(p[1] for p in points)-miny))
            out.append(f'<text x="{x}" y="{y}">{e(name)}</text>')
            for px, py in points:
                out.append(f'<circle cx="{x+(px-minx)*zoom:.2f}" cy="{y+8+(py-miny)*zoom:.2f}" r=".6" fill="#a0bad0"/>')
            x += width / 2
    out.append("</svg>")
    return "\n".join(out) + "\n"


def _topology_stage_preview(debug: dict, graph: TCNetlist, stage: str) -> str:
    """Render algorithm-process stages instead of only the final routed board."""
    topology = debug.get("topology", {})
    board = debug.get("logical_board", {"components": []})
    decisions = topology.get("decisions", [])
    planned = topology.get("planned_skeletons", {})
    components = board.get("components", [])
    points = [tuple(component["pos"]) for component in components]
    for skeleton in planned.values():
        start = skeleton["start"]
        end = skeleton["end"]
        lane = skeleton["lane"]
        points.extend(
            ((lane, start), (lane, end)) if skeleton["vertical"]
            else ((start, lane), (end, lane))
        )
    points.extend(tuple(decision["position"]) for decision in decisions)
    left = min((point[0] for point in points), default=0) - 8
    top = min((point[1] for point in points), default=0) - 8
    right = max((point[0] for point in points), default=32) + 8
    bottom = max((point[1] for point in points), default=32) + 8
    width, height = 760, 460
    span_x = max(1, right-left)
    span_y = max(1, bottom-top)
    scale = min((width-40)/span_x, (height-50)/span_y)

    def point(value):
        return 20 + (value[0]-left)*scale, 30 + (value[1]-top)*scale

    def e(value):
        return escape(str(value), quote=True)

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}">',
        f'<title>{e(graph.name)} · topology {e(stage)}</title>',
        f'<rect width="{width}" height="{height}" fill="#101923"/>',
        '<style>text{font:10px monospace;fill:#dbe8f5}.small{font-size:7px}'
        '.wire{stroke:#e7a66e;stroke-width:2;fill:none}'
        '.candidate{fill:#7ec7cc;stroke:#d7ffff;stroke-width:.6}</style>',
        f'<text x="12" y="18">{e(graph.name)} · {e(stage)} '
        f'· components={len(components)} · skeletons={len(planned)}</text>',
    ]
    if stage != "netlist":
        for net_id, skeleton in planned.items():
            lane = skeleton["lane"]
            start = skeleton["start"]
            end = skeleton["end"]
            a = point((lane, start)) if skeleton["vertical"] else point((start, lane))
            b = point((lane, end)) if skeleton["vertical"] else point((end, lane))
            color = "#e7a66e" if stage != "key_nets" else "#8ed7ad"
            out.append(
                f'<line class="wire" x1="{a[0]:.2f}" y1="{a[1]:.2f}" '
                f'x2="{b[0]:.2f}" y2="{b[1]:.2f}" stroke="{color}">'
                f'<title>net {e(net_id)}</title></line>'
            )
            out.append(
                f'<text class="small" x="{a[0]+2:.2f}" y="{a[1]-2:.2f}" '
                f'fill="{color}">n{e(net_id)}</text>'
            )
    for index, component in enumerate(components):
        x, y = point(tuple(component["pos"]))
        color = "#9ad5b2" if component["kind"] == "cc_input" else (
            "#ffc289" if component["kind"] == "cc_output" else "#a0bad0"
        )
        out.append(
            f'<rect x="{x-1.5:.2f}" y="{y-1.5:.2f}" width="3" height="3" '
            f'fill="{color}"><title>{e(component["kind"])} #{index}</title></rect>'
        )
    if stage in {"skeleton_candidates", "functional_fill"}:
        for decision in decisions:
            x, y = point(tuple(decision["position"]))
            color = "#f1d66f" if decision["strategy"].startswith("skeleton") else "#7ec7cc"
            out.append(
                f'<circle class="candidate" cx="{x:.2f}" cy="{y:.2f}" r="2.2" '
                f'fill="{color}"><title>component {decision["component"]}: '
                f'{e(decision["strategy"])}</title></circle>'
            )
    if stage == "skeleton_adjustments":
        for event in topology.get("skeleton_events", []):
            if event.get("action") != "extend":
                continue
            net_id = str(event["net"])
            skeleton = planned.get(net_id)
            if skeleton is None:
                continue
            lane = skeleton["lane"]
            old = event["old_end"]
            new = event["new_end"]
            a = point((lane, old)) if skeleton["vertical"] else point((old, lane))
            b = point((lane, new)) if skeleton["vertical"] else point((new, lane))
            out.append(
                f'<line x1="{a[0]:.2f}" y1="{a[1]:.2f}" x2="{b[0]:.2f}" '
                f'y2="{b[1]:.2f}" stroke="#f18f8f" stroke-width="1.2" '
                f'stroke-dasharray="3 2"><title>extend net {e(net_id)}</title></line>'
            )
    out.append("</svg>")
    return "\n".join(out) + "\n"


def _compiler_debug(directory, graph, recognition):
    operations = [asdict(operation) for operation in graph.lowering_operations.values()]
    mux = [asdict(group) for group in graph.mux_lowerings.values()]
    chunks = [asdict(group) for group in graph.chunk_lowerings.values()]
    ports = [asdict(bundle) for bundle in graph.port_bundles.values()]
    invalid = validate_provenance(graph)
    _json(directory / "target_capabilities.json", {
        "format_version": TARGET.format_version,
        "components": {kind: {"maximum_width": physical_width_limit(kind), "pins": pins}
                       for kind, pins in PIN_LAYOUT.items() if kind != "decoder_pin"},
        "port_chunk_widths": TARGET.legal_chunk_widths("port"),
        "rotations": TARGET.rotations,
    })
    _json(directory / "logical_values.json", {"ports": ports, "cells": [
        {key: operation[key] for key in ("cell", "inputs", "outputs", "output_spans")}
        for operation in operations
    ]})
    ids_by_port = {node["label"]: node["id"] for node in graph.nodes
                   if node["kind"] in ("cc_input", "cc_output")}
    _json(directory / "physical_bundles.json", {
        "ports": [{**port, "members": [
            {"signal": ids_by_port[label], "logical_offset": offset, "width": width}
            for label, offset, width in port["chunks"]
        ]} for port in ports],
        "groups": chunks,
    })
    _json(directory / "lowering_trace.json", {"operations": operations})
    _json(directory / "lowering_provenance.json", {
        "components": graph.provenance, "mux_trees": mux, "chunk_groups": chunks,
        "invalid_regions": invalid,
    })
    buses = recognition.logical_buses if recognition else {}
    _json(directory / "logical_bus_groups.json", {"groups": [
        {"id": name, "members": [
            {"offset": offset, "net": net, "width": recognition.nets[net].width,
             "role": recognition.nets[net].role}
            for offset, net in members
        ]}
        for name, members in buses.items()
    ]})
    sources = []
    stack = [recognition.root] if recognition else []
    while stack:
        item = stack.pop()
        stack.extend(reversed(item.children))
        source = item.hints.get("source")
        if source is None:
            source = ("generic_fallback" if item.kind == "unstructured" else
                      "rtl_hierarchy" if item.kind == "repeat" else "topology_inference")
        sources.append({"id": item.id, "kind": item.kind, "source": source, "nodes": item.nodes})
    _json(directory / "structure_sources.json", {"regions": sources})
    if recognition:
        architecture = _structure_graph(recognition, graph)
        architecture.update(operations=operations, mux_trees=mux, chunk_groups=chunks)
        _json(directory / "architecture_graph.json", architecture)
    compiler_nodes = {node for region in sources if region["source"] == "compiler_provenance"
                      for node in region["nodes"]}
    fallback_nodes = {node for region in sources if region["source"] == "generic_fallback"
                      for node in region["nodes"]} - compiler_nodes
    ownership = max(1, len(graph.nodes))
    return {
        "maximum_logical_width": graph.wide_report["maximum_logical_width"],
        "maximum_physical_width": graph.wide_report["maximum_physical_width"],
        "compiler_structure_component_coverage": len(compiler_nodes) / ownership,
        "generic_fallback_component_coverage": len(fallback_nodes) / ownership,
        "topology_inference_component_coverage": sum(
            node["id"] not in compiler_nodes | fallback_nodes for node in graph.nodes
            if node["kind"] not in ("cc_input", "cc_output")
        ) / ownership,
        "dangling_provenance_references": sum("dangling" in reason for reason in invalid.values()),
        "logical_value_count": len(ports) + sum(len(op["outputs"]) for op in operations),
        "physical_bundle_count": sum(len(port["chunks"]) > 1 for port in ports) + len(chunks),
        "physical_chunk_count": sum(len(port["chunks"]) for port in ports)
                                + sum(len(group["chunks"]) for group in chunks),
        "lazy_concat_count": sum(op["operator"] == "$concat" for op in operations),
        "materialized_concat_count": graph.wide_report.get("materialized_concat_count", 0),
        "materialization_cache_hits": graph.wide_report.get("materialization_cache_hits", 0),
        "optimized_component_count": sum(op["removed_components"] for op in operations),
        "lowering_operation_count": len(operations),
        "unsupported_operation_count": len(graph.wide_report["unsupported_wide_operations"]),
        "provenance_component_coverage": len(graph.provenance) / max(1, len(graph.nodes)),
        "provenance_net_coverage": (sum(n in graph.signal_bits or n in graph.provenance for n in recognition.nets)
                                    / max(1, len(recognition.nets))) if recognition else 0,
        "compiler_structure_count": sum(region["source"] == "compiler_provenance" for region in sources),
        "inferred_structure_count": sum(region["source"] == "topology_inference" for region in sources),
        "logical_bus_group_count": len(buses),
        "invalid_provenance_regions": len(invalid),
    }


def _logical_mapping_svg(graph):
    rows = []
    for name, port in graph.port_bundles.items():
        chunks = " + ".join(f"{label} ({width} bit)" for label, _, width in port.chunks)
        rows.append(f"{name} ({port.width} bit)  →  {chunks}")
    for tree in graph.mux_lowerings.values():
        live = sum(step.component is not None for step in tree.steps)
        rows.append(f"{tree.cell} · {tree.logical_width} bit → {live} MUX / {len(tree.steps)} logical steps")
    for group in graph.chunk_lowerings.values():
        widths = " + ".join(str(chunk.width) for chunk in group.chunks)
        rows.append(f"{group.cell} · {group.kind} · {group.width} bit → {widths}")
    width = max(360, 30 + max((len(row) for row in rows), default=0) * 9)
    text = "".join(f'<text x="15" y="{24 + i*22}">{escape(row)}</text>' for i, row in enumerate(rows))
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{max(36, len(rows)*22 + 18)}">'
            f'<g font-family="monospace" font-size="13">{text}</g></svg>')


def write_debug(
    directory: Path, debug: dict, graph: TCNetlist, *, layout: bool, routing: bool,
    svg: bool, error: str | None = None,
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    config_metadata = debug.get("config_metadata")
    if config_metadata is not None:
        _json(
            directory / "effective_config.json",
            config_metadata.debug_dict(
                layout_mode=debug.get("layout_mode", "semantic")
            ),
        )
    if "search" in debug:
        _json(directory / "layout_search.json", debug["search"])
        _json(directory / "inferred_regions.json", debug.get("inferred_regions", []))
        if "hierarchy_scopes" in debug:
            _json(directory / "hierarchy_scopes.json", debug["hierarchy_scopes"])
        if "physical_regions" in debug:
            _json(directory / "physical_regions.json", debug["physical_regions"])
    if "adaptive_topology" in debug:
        _json(directory / "adaptive_topology.json", debug["adaptive_topology"])
        congestion = (
            debug["adaptive_topology"].get("congestion_after")
            or debug["adaptive_topology"].get("congestion_before")
        )
        if congestion and "buckets" in congestion:
            _json(directory / "congestion_heatmap.json", congestion)
            if svg:
                from .tc_congestion import congestion_svg
                (directory / "congestion_heatmap.svg").write_text(
                    congestion_svg(congestion), encoding="utf-8",
                )
    board = debug.get("logical_board", debug.get("board", {"components": [], "wires": []}))
    trace = debug.get("trace", {})
    if "pcl" in trace:
        _json(directory / "pcl.json", trace["pcl"])
    if "regional" in trace:
        _json(directory / "regions.json", trace["regional"])
    compiler_metrics = {}
    if layout:
        compiler_metrics = _compiler_debug(directory, graph, debug.get("recognition"))
        _json(directory / "layout.json", {
            "selected": debug.get("selected"),
            "target": debug.get("search", {}).get("target", "foundry"),
            "layout_seconds": debug.get("placement_seconds"),
            "candidates": debug.get("candidates", []),
            "columns": trace.get("columns"),
            "components": [
                {"node": i, "instance": graph.instance_paths.get(i), **c}
                for i, c in enumerate(board["components"])
            ],
        })
    routes = _net_wires(board, debug.get("nets", {}))
    if routing:
        _json(directory / "routing.json", {"channels": trace.get("channels", []),
                                          "bus_groups": trace.get("bus_groups", {}),
                                          "global_routes": trace.get("global_routes", {}),
                                          "schematic_tracks": trace.get("constructive", {}).get("tracks", []),
                                          "nets": routes})
    if svg:
        preview = _preview(board, routes, debug, graph)
        if error:
            preview = preview.replace("</svg>", f"<desc>{escape(error)}</desc></svg>")
        (directory / "preview.svg").write_text(preview, encoding="utf-8")
        if debug.get("recognition") is not None:
            semantic = _preview(board, routes, debug, graph, semantic=True)
            if error:
                semantic = semantic.replace("</svg>", f"<desc>{escape(error)}</desc></svg>")
            (directory / "semantic_layout.svg").write_text(semantic, encoding="utf-8")
            (directory / "architecture_preview.svg").write_text(semantic, encoding="utf-8")
            (directory / "logical_to_physical.svg").write_text(_logical_mapping_svg(graph), encoding="utf-8")
            if trace.get("constructive"):
                (directory / "schematic_layout.svg").write_text(semantic, encoding="utf-8")
            if debug.get("topology") is not None:
                (directory / "stage_topology.svg").write_text(semantic, encoding="utf-8")
                for filename, stage in (
                    ("stage_netlist.svg", "netlist"),
                    ("stage_key_nets.svg", "key_nets"),
                    ("stage_initial_skeletons.svg", "initial_skeletons"),
                    ("stage_skeleton_candidates.svg", "skeleton_candidates"),
                    ("stage_functional_fill.svg", "functional_fill"),
                    ("stage_skeleton_adjustments.svg", "skeleton_adjustments"),
                ):
                    (directory / filename).write_text(
                        _topology_stage_preview(debug, graph, stage),
                        encoding="utf-8",
                    )
            candidates = debug.get("candidates", [])

            def stage_board(candidate):
                if candidate is None:
                    return board
                positions = candidate["positions"]
                return {
                    "components": [
                        {**component, "pos": tuple(positions.get(component["node_id"], component["pos"]))}
                        if "node_id" in component else
                        {**component, "pos": tuple(positions.get(index, component["pos"]))}
                        for index, component in enumerate(board["components"])
                    ],
                    "wires": [],
                }

            floorplan_candidate = next((item for item in candidates
                                        if item["name"] in ("semantic-wide", "semantic-tall")),
                                       candidates[0] if candidates else None)
            compact_candidate = next((item for item in candidates if "+packed" in item["name"]),
                                     floorplan_candidate)
            stage_views = {
                "stage_structure.svg": board,
                "stage_floorplan.svg": stage_board(floorplan_candidate),
                "stage_compact.svg": stage_board(compact_candidate),
            }
            for filename, stage in stage_views.items():
                image = _preview(stage, [], debug, graph, semantic=True)
                (directory / filename).write_text(image, encoding="utf-8")
            (directory / "stage_routed.svg").write_text(preview, encoding="utf-8")
            if debug.get("constructive") is not None:
                constructive_preview = _preview(board, routes, debug, graph, semantic=True)
                for filename in (
                    "stage_anchors.svg",
                    "stage_frontier.svg",
                    "stage_constructive.svg",
                    "stage_trial_routing.svg",
                ):
                    (directory / filename).write_text(
                        constructive_preview, encoding="utf-8")
                (directory / "stage_final_routed.svg").write_text(preview, encoding="utf-8")
    recognition = debug.get("recognition")
    if layout and recognition is not None:
        _json(directory / "structure_graph.json", _structure_graph(recognition, graph))
        _json(directory / "structure_tree.json", _structure_data(recognition.root))
        _json(directory / "placement_constraints.json", _placement_constraints(debug, recognition))
        _json(directory / "area_report.json",
              analyze_area(recognition, board, debug.get("geometry"), trace,
                           debug.get("nets", {})))
        constructive = debug.get("constructive")
        if constructive is not None:
            _json(directory / "placement_decisions.json", {
                "selected": debug.get("selected"),
                "decisions": constructive.get("decisions", []),
            })
            _json(directory / "constructive_trace.json", constructive)
        topology = debug.get("topology")
        if topology is not None:
            _json(directory / "topology_trace.json", topology)
            _json(directory / "skeletons.json", topology.get("skeletons", {}))
    metrics = {**debug.get("metrics", {}), **compiler_metrics}
    metrics["recognition_seconds"] = debug.get("recognition_seconds")
    if tracks := trace.get("constructive", {}).get("tracks"):
        bus_tracks = [track for track in tracks if track["kind"] == "Logical Bus"]
        metrics["reserved_logical_bus_tracks"] = len(bus_tracks)
        metrics["used_logical_bus_tracks"] = sum(track["actual"] is not None for track in bus_tracks)
    if debug.get("selected") is not None:
        metrics.setdefault("strategy", debug["selected"])
    if debug.get("wide_report") is not None:
        _json(directory / "wide_vector_report.json", debug["wide_report"])
    _json(directory / "layout_metrics.json", metrics)
    validation = {"ok": error is None, "error": error,
                  "rejected_candidates": debug.get("rejected", [])}
    if debug.get("layout_mode") == "blackbox-extreme" or metrics.get("ignore_component_bodies"):
        validation.update(ignore_component_bodies=True, body_contacts=metrics.get("body_contacts"))
    _json(directory / "validation.json", validation)
