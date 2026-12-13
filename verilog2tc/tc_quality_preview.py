"""Observational, common-scale SVG rendering for final TC boards."""

from __future__ import annotations

from html import escape

from .tc_geometry import layout_footprint
from .tc_routing_readback import routing_roles
from .tc_topology import analyze_nets
from .tc_validation import layout_components, validate_layout


ROLE_COLORS = {
    "shared_operand": "#1565c0",
    "clock_reset": "#7b1fa2",
    "control": "#c62828",
    "feedback": "#ef6c00",
    "main_datapath": "#00838f",
    "result_collection": "#2e7d32",
    "external_input": "#6a1b9a",
    "inter_region": "#ad1457",
    "local_connection": "#546e7a",
}


def board_bounds(graph, board, *, margin=1):
    geometry = validate_layout(graph, board)
    components = layout_components(graph, board["components"])
    shapes = [layout_footprint(item["kind"], item["pos"], item["rot"])
              for item in components]
    points = [
        point for shape in shapes
        for point in (*shape.body, *shape.inputs, *shape.outputs)
    ]
    points.extend(
        tuple(point) for wire in board["wires"] for point in wire["points"]
    )
    if not points:
        return (0, 0, 0, 0)
    xs, ys = zip(*points)
    return min(xs)-margin, min(ys)-margin, max(xs)+margin, max(ys)+margin


def _wire_owners(graph, board):
    components = layout_components(graph, board["components"])
    shapes = [layout_footprint(item["kind"], item["pos"], item["rot"])
              for item in components]
    drivers = {shape.output: index for index, shape in enumerate(shapes)
               if shape.output is not None}
    result = []
    for group in validate_layout(graph, board).nets:
        owners = drivers.keys() & set(group["endpoints"])
        net_id = drivers[next(iter(owners))] if len(owners) == 1 else None
        result.append((net_id, group["wires"]))
    return result


def _inner(graph, board, *, bounds, styling, role_colored):
    left, top, right, bottom = bounds
    components = layout_components(graph, board["components"])
    shapes = [layout_footprint(item["kind"], item["pos"], item["rot"])
              for item in components]
    nets = analyze_nets(graph)
    out = [f'<g data-style="{styling}">']
    for net_id, records in _wire_owners(graph, board):
        role = "local_connection"
        label = "unowned"
        if net_id is not None and net_id in nets:
            roles = routing_roles(graph, nets[net_id], {})
            role = roles[0] if roles else "local_connection"
            label = "/".join(nets[net_id].names)
        color = ROLE_COLORS.get(role, ROLE_COLORS["local_connection"]) if role_colored else "#202124"
        out.append(
            f'<g data-role="{escape(role)}" data-net="{"" if net_id is None else net_id}" '
            f'stroke="{color}" fill="none" stroke-width=".45" stroke-linecap="square">'
            f'<title>net {"" if net_id is None else net_id}: {escape(label)} ({escape(role)})</title>'
        )
        for record in records:
            points = " ".join(f"{x},{y}" for x, y in record["points"])
            out.append(f'<polyline points="{points}"/>')
        out.append("</g>")
    for node_id, (node, shape) in enumerate(zip(components, shapes, strict=True)):
        kind = node["kind"]
        xs = [point[0] for point in shape.body]
        ys = [point[1] for point in shape.body]
        if xs:
            box = min(xs), min(ys), max(xs), max(ys)
        else:
            x, y = node["pos"]
            box = x, y, x, y
        x0, y0, x1, y1 = box
        if styling == "game":
            fill = "#f8bbd0" if kind == "cc_input" else (
                "#c8e6c9" if kind == "cc_output" else "#bbdefb"
            )
            stroke = "#0d47a1"
        else:
            fill = "#fff" if role_colored else "#eceff1"
            stroke = "#455a64"
        out.append(
            f'<g data-node="{node_id}" data-kind="{escape(kind)}">'
            f'<title>node {node_id} {escape(kind)} {escape(node.get("user_label", node.get("label", "")))}</title>'
            f'<rect x="{x0}" y="{y0}" width="{x1-x0+1}" height="{y1-y0+1}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width=".22"/>'
        )
        for pin in shape.inputs:
            out.append(
                f'<circle cx="{pin[0]}" cy="{pin[1]}" r=".28" fill="#c62828"/>'
            )
        for pin in shape.outputs:
            out.append(
                f'<circle cx="{pin[0]}" cy="{pin[1]}" r=".34" fill="#2e7d32"/>'
            )
        out.append("</g>")
    out.append("</g>")
    return "\n".join(out)


def render_preview(graph, board, *, title="", bounds=None, styling="schematic"):
    bounds = bounds or board_bounds(graph, board)
    left, top, right, bottom = bounds
    width, height = right-left+1, bottom-top+1
    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{left} {top} {width} {height}" '
        'style="max-width:100%;height:auto;background:#fff" shape-rendering="geometricPrecision">',
        f"<title>{escape(title or graph.name)}</title>",
        _inner(graph, board, bounds=bounds, styling=styling, role_colored=False),
        "</svg>",
    ])


def render_role_map(graph, board, *, title="", bounds=None):
    bounds = bounds or board_bounds(graph, board)
    left, top, right, bottom = bounds
    width, height = right-left+1, bottom-top+1
    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{left} {top} {width} {height}" '
        'style="max-width:100%;height:auto;background:#fff">',
        f"<title>{escape(title or graph.name)} role map</title>",
        _inner(graph, board, bounds=bounds, styling="role", role_colored=True),
        "</svg>",
    ])


def render_game_style(graph, board, *, title="", bounds=None):
    return render_preview(
        graph, board, title=title, bounds=bounds, styling="game",
    ).replace('shape-rendering="geometricPrecision"', 'shape-rendering="crispEdges"')


def render_contact_sheet(panels, *, title="Layout comparison") -> str:
    if not panels:
        return '<svg xmlns="http://www.w3.org/2000/svg"><desc>unavailable</desc></svg>'
    bounds = []
    for panel in panels:
        bounds.append(panel.get("bounds") or board_bounds(panel["graph"], panel["board"]))
    common = (
        min(item[0] for item in bounds),
        min(item[1] for item in bounds),
        max(item[2] for item in bounds),
        max(item[3] for item in bounds),
    )
    panel_w = common[2]-common[0]+1
    panel_h = common[3]-common[1]+1
    label_h = 3
    columns = min(2, len(panels))
    rows = (len(panels)+columns-1)//columns
    total_w = columns*panel_w
    total_h = rows*(panel_h+label_h)
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total_w} {total_h}" '
        'style="max-width:100%;height:auto;background:#fafafa">',
        f"<title>{escape(title)}</title>",
    ]
    for index, panel in enumerate(panels):
        column, row = index % columns, index // columns
        x, y = column*panel_w, row*(panel_h+label_h)
        out.append(
            f'<text x="{x+0.5}" y="{y+1.2}" font-size="1.2" font-family="sans-serif" '
            f'fill="#111">{escape(panel.get("label", str(index)))}</text>'
        )
        out.append(
            f'<svg x="{x}" y="{y+label_h}" width="{panel_w}" height="{panel_h}" '
            f'viewBox="{common[0]} {common[1]} {panel_w} {panel_h}" '
            'preserveAspectRatio="xMidYMid meet" data-grid-unit="1">'
        )
        out.append(_inner(
            panel["graph"], panel["board"], bounds=common,
            styling="game", role_colored=True,
        ))
        out.append("</svg>")
    out.append("</svg>")
    return "\n".join(out)
