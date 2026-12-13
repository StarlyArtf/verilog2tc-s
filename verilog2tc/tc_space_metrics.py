"""Space occupied by physical cells and wire tracks on a decoded board."""

from collections import Counter, defaultdict
from statistics import mean

from .tc_area_report import _wire_cells
from .tc_layout_invariants import pin_escape


def reserved_cells(components, shapes):
    return set().union(*(
        set(shape.body) | set(shape.inputs) | set(shape.outputs)
        | pin_escape(component["kind"], shape, component["rot"])
        for component, shape in zip(components, shapes, strict=True)
    ))


def _gaps(values):
    order = sorted(set(values))
    return [(a+1, b-1) for a, b in zip(order, order[1:]) if b-a > 1]


def channel_usage(board, axis, lo, hi, *, guides=(), endpoint_clearance=1):
    """Measure parallel track demand with an interval sweep along the channel."""
    events = Counter()
    rails = defaultdict(list)
    through = 0
    for wire in board["wires"]:
        for a, b in zip(wire["points"], wire["points"][1:]):
            if a[axis] == b[axis] and lo <= a[axis] <= hi:
                start, end = sorted((a[1-axis], b[1-axis]))
                rails[a[axis]].append((start, end))
            elif min(a[axis], b[axis]) < lo <= hi < max(a[axis], b[axis]):
                through += 1
    reuse = {}
    for lane, spans in rails.items():
        merged = []
        for start, end in sorted(spans):
            if merged and start <= merged[-1][1]+1:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        for start, end in merged:
            events[start] += 1
            events[end+1] -= 1
        reuse[lane] = [[a[1]+1, b[0]-1] for a,b in zip(merged, merged[1:])]
    direction = "vertical" if axis == 0 else "horizontal"
    reserved = {t["lane"] for t in guides
                if t["preferred_direction"] == direction and lo <= t["lane"] <= hi}
    used = {t["lane"] for t in guides
            if t["preferred_direction"] == direction and lo <= t["lane"] <= hi and t["actual"]}
    peak = count = 0
    for _, delta in sorted(events.items()):
        count += delta
        peak = max(peak, count)
    width = hi-lo+1
    return {
        "axis": "xy"[axis], "start": lo, "end": hi, "width": width,
        "parallel_lanes": len(rails), "unused_lanes": width-len(rails),
        "peak_parallel_segments": peak, "perpendicular_segments": through,
        "pin_escape_cells_per_side": endpoint_clearance,
        "reserved_lanes": len(reserved), "used_reserved_lanes": len(used),
        "unused_reserved_lanes": len(reserved-used),
        "eligible_reuse_intervals": reuse,
    }


def _largest_empty(occupied, bounds):
    # Compress unoccupied rows and columns into weighted histogram cells.
    x0, y0, x1, y1 = bounds
    rows = {}
    x_breaks = {x0, x1+1}
    for x, y in occupied:
        rows.setdefault(y, set()).add(x)
        x_breaks.update((x, x+1))
    xs = sorted(x_breaks)
    ys = sorted({y0, y1+1, *rows, *(y+1 for y in rows)})
    heights = [0] * (len(xs)-1)
    best, rect = 0, None
    for y, end in zip(ys, ys[1:]):
        blocked = rows.get(y, ())
        stack = []
        for i in range(len(xs)):
            if i < len(heights):
                heights[i] = 0 if xs[i] in blocked else heights[i] + end-y
                height = heights[i]
            else:
                height = 0
            left = i
            while stack and stack[-1][1] > height:
                left, h = stack.pop()
                area = (xs[i]-xs[left])*h
                if area > best:
                    best = area
                    rect = (xs[left], end-h, xs[i]-1, end-1)
            if height and (not stack or stack[-1][1] != height):
                stack.append((left, height))
    return {"area": best, "bounds": rect}


def measure_space(graph, board, components, shapes, read, tracks):
    body = set().union(*(shape.body for shape in shapes))
    pins = {p for shape in shapes for p in (*shape.inputs, *shape.outputs)}
    occupied = body | pins | _wire_cells(board["wires"])
    xs, ys = zip(*occupied)
    bounds = x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    width, height = read.geometry.bounds
    area = (x1-x0+1)*(y1-y0+1)
    empty = [_gaps(p[axis] for p in occupied) for axis in (0, 1)]
    empty_x, empty_y = (sum(b-a+1 for a, b in axis) for axis in empty)
    empty_area = empty_x*(y1-y0+1) + empty_y*(x1-x0+1) - empty_x*empty_y
    protected = reserved_cells(components, shapes)
    channels = [channel_usage(board, axis, a, b, guides=tracks)
                for axis in (0, 1) for a, b in _gaps(p[axis] for p in protected)]
    lengths = {net: sum(abs(a[0]-b[0])+abs(a[1]-b[1]) for wire in wires
                        for a, b in zip(wire["points"], wire["points"][1:]))
               for net, wires in read.wires.items()}
    distances, aux = [], []
    auxiliary = {"static_indexer", "constant", "concatenator_2", "not_bit", "not_word"}
    for net_id, info in read.nets.items():
        anchor = components[net_id]["pos"]
        targets = [components[sink["node"]]["pos"] for sink in info["sinks"]]
        if targets:
            distance = min(abs(x-anchor[0]) + abs(y-anchor[1]) for x, y in targets)
            distances.append(distance)
            if graph.nodes[net_id]["kind"] in auxiliary:
                aux.append(distance)
    guides = [track for track in tracks if track["kind"] == "Logical Bus"]
    metrics = {
        "layout_area": width*height, "coordinate_space_area": area,
        "layout_width": width, "layout_height": height,
        "component_footprint_area": len(body), "component_occupancy_ratio": len(body)/area,
        "component_and_wire_occupancy_ratio": len(occupied)/area,
        "largest_empty_rectangle": _largest_empty(occupied, bounds),
        "empty_strip_area": empty_area, "empty_strip_ratio": empty_area/area,
        "nearest_connected_component_distance": mean(distances) if distances else None,
        "average_routing_channel_width": mean(c["width"] for c in channels) if channels else 0,
        "unused_channel_capacity": sum(c["unused_lanes"] for c in channels),
        "auxiliary_component_attachment_distance": mean(aux) if aux else None,
        "io_types_wire_length": next((lengths.get(n["id"], 0) for n in graph.nodes
                                      if n["kind"] == "cc_input" and n["label"] == "io_types"), None),
        "total_wire_length": read.geometry.length, "crossing_count": read.geometry.crossings,
        "bend_count": read.geometry.bends,
        "logical_bus_track_retention": {"used": sum(bool(t["actual"]) for t in guides), "required": len(guides)},
    }
    return metrics, {"bounds": bounds, "x_strips": empty[0], "y_strips": empty[1],
                     "largest": metrics["largest_empty_rectangle"]}, channels, lengths
