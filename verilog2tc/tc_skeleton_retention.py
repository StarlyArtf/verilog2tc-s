"""Compare planned skeleton geometry with final read-back routing evidence."""

from __future__ import annotations

from collections import Counter

from .tc_geometry import layout_footprint
from .tc_topology import analyze_nets
from .tc_validation import layout_components, validate_layout


def _cells(points):
    output = set()
    for start, end in zip(points, points[1:]):
        dx = (end[0] > start[0]) - (end[0] < start[0])
        dy = (end[1] > start[1]) - (end[1] < start[1])
        output.update(
            (start[0] + step*dx, start[1] + step*dy)
            for step in range(abs(end[0]-start[0]) + abs(end[1]-start[1]) + 1)
        )
    return output


def _planned_trunk(entry):
    if "points" in entry:
        start, end = entry["points"]
    elif entry.get("vertical"):
        start, end = (entry["lane"], entry["start"]), (entry["lane"], entry["end"])
    else:
        start, end = (entry["start"], entry["lane"]), (entry["end"], entry["lane"])
    return tuple(start), tuple(end)


def _final_cells(entry):
    output = set()
    if entry.get("trunk"):
        output.update(_cells(tuple(tuple(point) for point in entry["trunk"])))
    for branch in entry.get("branches", ()):
        output.update(_cells(tuple(tuple(point) for point in branch)))
    return output


def _consumer_points(graph, board):
    validate_layout(graph, board)
    components = layout_components(graph, board["components"])
    shapes = [layout_footprint(item["kind"], item["pos"], item["rot"])
              for item in components]
    result = {}
    for net_id, net in analyze_nets(graph).items():
        result[net_id] = [
            (pin.node, shapes[pin.node].inputs[pin.index])
            for pin in net.sinks
        ]
    return result


def _distance_to_cells(point, cells):
    if not cells:
        return None
    return min(abs(point[0]-x) + abs(point[1]-y) for x, y in cells)


def compare_skeleton_retention(planned, final, graph, board) -> dict:
    consumers = _consumer_points(graph, board)
    planned = {int(key): value for key, value in (planned or {}).items()}
    final = {int(key): value for key, value in (final or {}).items()}
    if not planned:
        return {
            "overall_status": "unavailable",
            "nets": {},
            "summary": {
                "overall_status": "unavailable",
                "status_counts": dict.fromkeys((
                    "direct_retained", "repaired_retained", "relocated_retained",
                    "discarded", "unavailable",
                ), 0),
                "reason": "no planned skeletons",
            },
        }

    rows = {}
    status_counts = Counter()
    for net_id, plan in sorted(planned.items()):
        planned_start, planned_end = _planned_trunk(plan)
        planned_cells = _cells((planned_start, planned_end))
        if net_id not in final:
            rows[str(net_id)] = {
                "status": "discarded",
                "geometry_coverage": 0.0,
                "consumer_access_retention": 0.0,
                "planned_trunk_length": len(planned_cells)-1,
                "final_trunk_length": 0,
                "covered_consumers": [],
                "branch_access_lengths": [],
                "unused_trunk_length": len(planned_cells)-1,
                "translation": None,
            }
            status_counts["discarded"] += 1
            continue
        evidence = final[net_id]
        final_cells = _final_cells(evidence)
        trunk = evidence.get("trunk")
        final_trunk_cells = (
            _cells(tuple(tuple(point) for point in trunk)) if trunk else set()
        )
        candidates = [((0, 0), planned_cells)]
        if trunk:
            for endpoint in (tuple(trunk[0]), tuple(trunk[-1])):
                dx, dy = endpoint[0]-planned_start[0], endpoint[1]-planned_start[1]
                candidates.append((
                    (dx, dy),
                    {(x+dx, y+dy) for x, y in planned_cells},
                ))
        translation, aligned = max(
            candidates,
            key=lambda item: (len(item[1] & final_cells), -sum(map(abs, item[0]))),
        )
        coverage = len(aligned & final_cells) / max(1, len(planned_cells))
        pins = evidence.get("access_points", ())
        pin_points = {tuple(point) for point in pins}
        sink_rows = consumers.get(net_id, [])
        retained_consumers = []
        branch_lengths = []
        for node, point in sink_rows:
            distance = _distance_to_cells(point, final_cells)
            if distance is not None and distance <= 1:
                retained_consumers.append(node)
            branch_lengths.append(distance if distance is not None else None)
        access_ratio = (
            len(retained_consumers) / len(sink_rows)
            if sink_rows and pin_points else 0.0
        )
        exact_trunk = aligned == final_trunk_cells
        if coverage >= 0.999 and access_ratio >= 0.999:
            status = "direct_retained" if translation == (0, 0) and exact_trunk else (
                "relocated_retained" if translation != (0, 0) else "repaired_retained"
            )
        elif coverage >= 0.5 and access_ratio > 0:
            status = "repaired_retained"
        else:
            status = "discarded"
        if final_trunk_cells and sink_rows:
            axis = 0 if max(x for x, _ in final_trunk_cells) != min(
                x for x, _ in final_trunk_cells
            ) else 1
            projections = [point[axis] for _, point in sink_rows]
            if projections:
                lo, hi = min(projections), max(projections)
                unused = sum(
                    not lo <= point[axis] <= hi for point in final_trunk_cells
                )
            else:
                unused = len(final_trunk_cells)
        else:
            unused = len(final_trunk_cells)
        rows[str(net_id)] = {
            "status": status,
            "geometry_coverage": coverage,
            "consumer_access_retention": access_ratio,
            "planned_trunk_length": len(planned_cells)-1,
            "final_trunk_length": len(final_trunk_cells)-1 if final_trunk_cells else 0,
            "covered_consumers": retained_consumers,
            "branch_access_lengths": branch_lengths,
            "unused_trunk_length": unused,
            "translation": list(translation),
        }
        status_counts[status] += 1

    statuses = set(status_counts)
    retained = {"direct_retained", "repaired_retained", "relocated_retained"}
    if statuses and statuses <= {"direct_retained"}:
        overall = "direct_retained"
    elif statuses and statuses <= retained:
        overall = "retained_with_changes"
    elif statuses & retained:
        overall = "mixed"
    elif statuses:
        overall = "discarded"
    else:
        overall = "unavailable"
    return {
        "overall_status": overall,
        "nets": rows,
        "summary": {
            "status_counts": {
                name: status_counts[name] for name in (
                    "direct_retained", "repaired_retained", "relocated_retained",
                    "discarded", "unavailable",
                )
            }
        },
    }
