"""Classify final layout cells by physical and SpacingPlan purpose."""

from __future__ import annotations

from collections import defaultdict
from html import escape

from .tc_geometry import layout_footprint
from .tc_layout_invariants import PORT_KINDS
from .tc_validation import layout_components, validate_layout


CLASS_ORDER = (
    "occupied", "routing_demand", "required_clearance",
    "temporary_reserved", "unknown", "invalid_empty",
)
CLASS_COLORS = {
    "occupied": "#263238",
    "routing_demand": "#1565c0",
    "required_clearance": "#90caf9",
    "temporary_reserved": "#f9a825",
    "unknown": "#9e9e9e",
    "invalid_empty": "#d32f2f",
}


def _wire_cells(points):
    result = set()
    for start, end in zip(points, points[1:]):
        dx = (end[0] > start[0]) - (end[0] < start[0])
        dy = (end[1] > start[1]) - (end[1] < start[1])
        result.update(
            (start[0] + step*dx, start[1] + step*dy)
            for step in range(abs(end[0]-start[0]) + abs(end[1]-start[1]) + 1)
        )
    return result


def _near(occupied, radius=1):
    result = set()
    for x, y in occupied:
        result.update(
            (x+dx, y+dy)
            for dx in range(-radius, radius+1)
            for dy in range(-radius, radius+1)
        )
    return result - occupied


def _spacing_rows(spacing):
    if spacing is None:
        return []
    if hasattr(spacing, "snapshot"):
        return [
            {
                "axis": item.axis,
                "boundary": item.boundary,
                "minimum": item.minimum,
                "preferred": item.preferred,
                "actual": item.actual,
                "demand": item.demand,
                "reasons": list(item.reasons),
                "related_nets": [],
                "expansions": [],
                "contractions": [],
            }
            for item in spacing.snapshot()
        ]
    return list(spacing.get("decisions", ()))


def classify_layout_space(
    graph, board, *, spacing=None, recognition=None, regions=None,
    bounds=None,
) -> dict:
    """Return non-ambiguous diagnostic sets from a final read-back board."""
    geometry = validate_layout(graph, board)
    components = layout_components(graph, board["components"])
    shapes = [layout_footprint(item["kind"], item["pos"], item["rot"])
              for item in components]
    body = set().union(*(shape.body for shape in shapes))
    pins = {point for shape in shapes for point in (*shape.inputs, *shape.outputs)}
    wire_cells = {
        cell for wire in board["wires"] for cell in _wire_cells(wire["points"])
    }
    occupied = body | pins | wire_cells
    clearance = _near(occupied, 1)
    routing_demand = set(wire_cells)
    temporary = set()
    reasons = defaultdict(list)

    anchors = {0: sorted({component["pos"][0] for component in components}),
               1: sorted({component["pos"][1] for component in components})}
    for decision in _spacing_rows(spacing):
        axis = int(decision["axis"])
        coordinate = anchors[axis]
        boundary = int(decision["boundary"])
        if boundary >= len(coordinate)-1:
            continue
        extra = max(0, int(decision["actual"])-int(decision["minimum"]))
        if not extra:
            continue
        low, high = coordinate[boundary], coordinate[boundary+1]
        if axis == 1:
            left_shapes = [
                shape for component, shape in zip(components, shapes, strict=True)
                if component["pos"][axis] == low
            ]
            right_shapes = [
                shape for component, shape in zip(components, shapes, strict=True)
                if component["pos"][axis] == high
            ]
            gap_low = max((b for shape in left_shapes for _, b in
                           (*shape.body, *shape.inputs, *shape.outputs)), default=low) + 1
            gap_high = min((b for shape in right_shapes for _, b in
                            (*shape.body, *shape.inputs, *shape.outputs)), default=high) - 1
            rows = range(gap_low, min(gap_high+1, gap_low+extra))
            cols = range(-2, 3)
            points = {(x, y) for y in rows for x in cols}
        else:
            left_shapes = [
                shape for component, shape in zip(components, shapes, strict=True)
                if component["pos"][axis] == low
            ]
            right_shapes = [
                shape for component, shape in zip(components, shapes, strict=True)
                if component["pos"][axis] == high
            ]
            gap_low = max((a for shape in left_shapes for a, _ in
                           (*shape.body, *shape.inputs, *shape.outputs)), default=low) + 1
            gap_high = min((a for shape in right_shapes for a, _ in
                            (*shape.body, *shape.inputs, *shape.outputs)), default=high) - 1
            cols = range(gap_low, min(gap_high+1, gap_low+extra))
            points = {(x, y) for x in cols for y in range(-2, 3)}
        points -= occupied | clearance
        temporary.update(points)
        label = ", ".join(decision.get("reasons", ())) or "spacing preference"
        for point in points:
            reasons[point].append(label)

    if regions is None:
        regions = {}
        if recognition is not None:
            candidates = sorted(
                (item for item in recognition.structures
                 if item.kind in {
                     "functional_region", "control_datapath", "mux_tree",
                     "carry_chain", "register_bank", "repeat", "fork_join", "chain",
                 }),
                key=lambda item: (len(item.nodes), item.id),
            )
            for item in candidates:
                member_shapes = [
                    shape for node_id, shape in enumerate(shapes)
                    if node_id in item.nodes
                ]
                points = [
                    point for shape in member_shapes
                    for point in (*shape.body, *shape.inputs, *shape.outputs)
                ]
                if not points:
                    continue
                xs, ys = zip(*points)
                regions[f"{item.kind}:{item.id}"] = (
                    min(xs)-2, min(ys)-2, max(xs)+2, max(ys)+2,
                )

    region_cells = {
        (x, y)
        for x0, y0, x1, y1 in regions.values()
        for x in range(x0, x1+1)
        for y in range(y0, y1+1)
    }
    assigned = occupied | routing_demand | clearance | temporary
    unknown = region_cells - assigned
    if bounds is None:
        points = [point for shape in shapes
                  for point in (*shape.body, *shape.inputs, *shape.outputs)]
        points.extend(wire_cells)
        if not points:
            return {
                "bounds": None,
                "classes": {name: [] for name in CLASS_ORDER},
                "counts": {name: 0 for name in CLASS_ORDER},
                "decisions": _spacing_rows(spacing),
                "unavailable": {"space": "no physical geometry"},
            }
        xs, ys = zip(*points)
        bounds = min(xs), min(ys), max(xs), max(ys)
    left, top, right, bottom = bounds
    all_cells = {
        (x, y)
        for x in range(left, right+1)
        for y in range(top, bottom+1)
    }
    invalid = all_cells - assigned - unknown
    classes = {
        "occupied": occupied,
        "routing_demand": routing_demand,
        "required_clearance": clearance,
        "temporary_reserved": temporary,
        "unknown": unknown,
        "invalid_empty": invalid,
    }
    return {
        "bounds": list(bounds),
        "classification_order": list(CLASS_ORDER),
        "classes": {name: sorted(points) for name, points in classes.items()},
        "counts": {name: len(points) for name, points in classes.items()},
        "cell_reasons": {
            f"{x},{y}": values for (x, y), values in sorted(reasons.items())
        },
        "decisions": _spacing_rows(spacing),
        "region_boxes": {name: list(box) for name, box in sorted(regions.items())},
        "unavailable": {},
    }


def render_spacing_map(observation) -> str:
    bounds = observation.get("bounds")
    if not bounds:
        return '<svg xmlns="http://www.w3.org/2000/svg"><desc>unavailable</desc></svg>'
    left, top, right, bottom = bounds
    width, height = right-left+1, bottom-top+1
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{left} {top} {width} {height}" '
        'style="max-width:100%;height:auto;background:#fff">',
        '<g shape-rendering="crispEdges">',
    ]
    for name in CLASS_ORDER:
        points = {tuple(point) for point in observation["classes"].get(name, ())}
        by_row = defaultdict(set)
        for x, y in points:
            by_row[y].add(x)
        for y, xs in sorted(by_row.items()):
            ordered = sorted(xs)
            run_start = previous = ordered[0]
            for x in ordered[1:] + [None]:
                if x is not None and x == previous+1:
                    previous = x
                    continue
                out.append(
                    f'<rect data-space="{name}" x="{run_start}" y="{y}" '
                    f'width="{previous-run_start+1}" height="1" '
                    f'fill="{CLASS_COLORS[name]}" opacity="{1 if name != "routing_demand" else .72}"/>'
                )
                if x is not None:
                    run_start = previous = x
    out.append('</g><g id="spacing-decisions" fill="#222" font-size=".35">')
    for index, decision in enumerate(observation.get("decisions", ())):
        movement = [
            item.get("reason", "") for item in (
                *decision.get("expansions", ()),
                *decision.get("contractions", ()),
            )
            if item.get("reason")
        ]
        label = (
            f'{decision["axis"]}:{decision["boundary"]} '
            f'{decision["minimum"]}/{decision["preferred"]}->{decision["actual"]} '
            + ", ".join((*decision.get("reasons", ()), *movement))
        )
        out.append(
            f'<text x="{left}" y="{top+0.7+index*0.55}" data-axis="{decision["axis"]}" '
            f'data-boundary="{decision["boundary"]}">{escape(label)}</text>'
        )
    out.append("</g></svg>")
    return "\n".join(out)
