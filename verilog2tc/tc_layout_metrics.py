"""Independent layout measurements on validated circuit geometry."""

from collections import defaultdict
import heapq
from statistics import mean, pvariance

from .tc_geometry import BoardGeometry, check_geometry
from .tc_ir import TCNetlist
from .tc_topology import Net, analyze_nets, instance_path, repeated_key
from .tc_validation import validate_layout


def evaluate_layout(
    circuit: dict, graph: TCNetlist | None = None, geometry: BoardGeometry | None = None,
    nets: dict[int, Net] | None = None, channels: list[dict] | None = None,
) -> dict:
    """Measure geometry alone, or also use pre-layout topology for semantic metrics."""
    if geometry is None:
        geometry = validate_layout(graph, circuit) if graph else check_geometry(
            circuit["components"], circuit["wires"], allow_diagonal=True)
    nets = analyze_nets(graph) if graph is not None and nets is None else nets or {}
    position = [c["pos"] for c in circuit["components"]]
    driver_by_point = {item.output: node for node, item in enumerate(geometry.footprints)
                       if item.output is not None}
    module_points = defaultdict(list)
    align = defaultdict(list)
    for node, (x, y) in enumerate(position):
        if graph is not None:
            path = instance_path(graph, node)
            if path and geometry.footprints[node].body:
                module_points[path[0].split("[", 1)[0]].extend(geometry.footprints[node].body)
            key = repeated_key(graph, node)
            if key:
                align[key, x].append(y)
    variances = [pvariance([b - a for a, b in zip(sorted(rows), sorted(rows)[1:])])
                 for rows in align.values() if len(rows) >= 3]
    same_y = total_pins = reverse = 0
    shared = []
    bus_groups = defaultdict(list)
    longest = {}
    for net in geometry.nets:
        driver = next((driver_by_point[p] for p in sorted(net["endpoints"]) if p in driver_by_point), None)
        if driver not in nets:
            continue
        info = nets[driver]
        source = info.driver
        sp = geometry.footprints[source.node].output
        dp = [geometry.footprints[p.node].inputs[p.index] for p in info.sinks]
        total_pins += len(dp)
        same_y += sum(y == sp[1] for _, y in dp)
        adjacency = defaultdict(list)
        wire_length = 0
        for w in net["wires"]:
            for a, b in zip(w["points"], w["points"][1:]):
                length = max(abs(a[0]-b[0]), abs(a[1]-b[1]))
                wire_length += length
                adjacency[a].append((b, length))
                adjacency[b].append((a, length))
        distance = {sp: 0}
        queue = [(0, sp)]
        while queue:
            current, here = heapq.heappop(queue)
            if current != distance[here]:
                continue
            for there, length in adjacency[here]:
                candidate = current + length
                if candidate >= distance.get(there, float("inf")):
                    continue
                distance[there] = candidate
                heapq.heappush(queue, (candidate, there))
        if not info.feedback:
            reverse += sum(here[0] - there[0] for here, edges in adjacency.items()
                           for there, _ in edges
                           if here[0] > there[0] and distance[here] < distance[there])
        sink_lengths = [distance[p] for p in dp]
        longest[driver] = max(sink_lengths)
        if len(dp) > 1:
            shared.append(max(0, 1 - wire_length / max(1, sum(sink_lengths))))
        if info.width == 1:
            for name, index, _ in info.bits:
                bus_groups[name].append((index, sp[1], sp[0]))

    boxes = {}
    for path, points in sorted(module_points.items()):
        xs, ys = zip(*points)
        boxes[path] = [min(xs), min(ys), max(xs), max(ys)]
    width, height = geometry.bounds
    radii = [len(group) for group in align.values()]
    eligible = sum(radii)
    regularity = []
    for group in bus_groups.values():
        if len({index for index, _, _ in group}) < 2 or len({x for _, _, x in group}) != 1:
            continue
        ordered = sorted(group)
        deltas = [b[1] - a[1] for a, b in zip(ordered, ordered[1:])]
        regularity.append(max(sum(d > 0 for d in deltas), sum(d < 0 for d in deltas)) / len(deltas))

    utilization = None
    if channels:
        fractions = []
        for channel in channels:
            intervals = [interval for track in channel["tracks"] for interval in track]
            if intervals:
                span = max(hi for _, hi in intervals) - min(lo for lo, _ in intervals) + 1
                fractions.append(sum(hi-lo+1 for lo, hi in intervals) / (span * len(channel["tracks"])))
        utilization = mean(fractions) if fractions else None
    return {
        "diagonal_steps": sum(abs(a[0]-b[0]) for w in circuit["wires"]
                              for a, b in zip(w["points"], w["points"][1:])
                              if a[0] != b[0] and a[1] != b[1]),
        "wire_length": geometry.length, "wire_bends": geometry.bends,
        "wire_crossings": geometry.crossings, "wire_records": len(circuit["wires"]),
        "width": width, "height": height, "area": width * height,
        "max_net_path": max(longest.values()) if longest else None, "longest_path_by_net": longest,
        "reverse_flow_length": reverse if nets else None,
        "pin_alignment": same_y / total_pins if total_pins else None,
        "component_alignment": sum(n for n in radii if n > 1) / eligible if eligible else None,
        "repeated_spacing_variance": mean(variances) if variances else None,
        "channel_utilization": utilization,
        "shared_wire_ratio": mean(shared) if shared else None,
        "module_bounds": boxes or None,
        "module_area": {k: (b[2] - b[0] + 1) * (b[3] - b[1] + 1) for k, b in boxes.items()} or None,
        "bus_order_score": mean(regularity) if regularity else None,
        "unconnected_pins": 0 if graph else None, "unexpected_connections": 0 if graph else None,
        "shorts": 0 if graph else None, "component_collisions": 0,
    }


def placement_cost(
    metrics: dict, style: str, components: int, rotations: int = 0,
    weights=None,
) -> float:
    """Score legal candidates only. Normalize by design size within each comparison."""
    n = max(1, components)
    crossings = metrics["wire_crossings"] / n
    bends = metrics["wire_bends"] / n
    length = metrics["wire_length"] / n
    area = metrics["area"] / n
    reverse = (metrics["reverse_flow_length"] or 0) / n
    pin_alignment = metrics["pin_alignment"] or 0
    regularity = metrics["component_alignment"] or 0
    congestion = metrics["channel_utilization"] or 0
    box = metrics["module_bounds"] or {}
    split = sum((b[2] - b[0]) + (b[3] - b[1]) for b in box.values()) / n
    bend_factor = weights.bend / 12 if weights is not None else 1
    length_factor = weights.wire_length if weights is not None else 1
    crossing_factor = weights.crossing / 30 if weights is not None else 1
    area_factor = weights.area if weights is not None else 1
    alignment_factor = weights.pin_alignment / 3 if weights is not None else 1
    common = 2 * bend_factor * bends + .035 * length_factor * length
    common += .025 * reverse + congestion
    common += 3 * alignment_factor * (1 - pin_alignment)
    common += 2 * (1 - regularity) + rotations / n
    if style == "compact":
        return common + crossing_factor * crossings + .075 * area_factor * area
    if style == "balanced":
        return common + 3 * crossing_factor * crossings + .035 * area_factor * area
    if style == "hierarchical":
        return common + 3 * crossing_factor * crossings + .008 * area_factor * area + 2 * split
    return common + 8 * crossing_factor * crossings + .008 * area_factor * area


def evaluate_schematic(board, recognition, trace):
    """Measure the decoded routes against actual endpoint ownership and reservations."""
    from collections import defaultdict
    from .tc_layout_debug import _net_wires
    from .tc_structure import CONTROL

    regions = trace["regions"]
    region_of = trace["region_of"]
    tracks = {track["net"]: track for track in trace["tracks"]}
    datapath = set(recognition.datapath)
    main, reverse = 0, 0
    intrusion = local_bends = trunk_length = shared_length = 0

    for route in _net_wires(board, recognition.nets):
        net = route["net"]
        source, *sinks = route["terminals"]
        related = {region_of[t["pin"]["node"]] for t in route["terminals"]}
        if net in datapath and not route["feedback"] and route["role"] not in CONTROL | {"CONSTANT"}:
            for sink in sinks:
                if sink["pin"]["node"] in datapath and sink["pin"]["role"] not in CONTROL:
                    main += 1
                    reverse += source["position"][0] > sink["position"][0]
        axes_at = defaultdict(set)
        track = tracks.get(net)
        shared = len(sinks) > 1
        unrelated = [box for name, box in regions.items()
                     if name not in related and "Boundary" not in name and name != "Internal Datapath"]
        for wire in route["wires"]:
            for a, b in zip(wire["points"], wire["points"][1:]):
                vertical = a[0] == b[0]
                axis = int(vertical)
                lo, hi = sorted((a[axis], b[axis]))
                coordinate = a[1-axis]
                axes_at[a].add(axis)
                axes_at[b].add(axis)
                for box in unrelated:
                    if box[1-axis] <= coordinate <= box[3-axis]:
                        intrusion += max(0, min(hi, box[axis+2])-max(lo, box[axis]))
                if shared:
                    shared_length += hi-lo
                    if (track and track["connected"] and
                        vertical == (track["direction"] == "vertical") and
                        coordinate == track["actual"][0][1-axis]):
                        first, last = track["actual"]
                        trunk_length += max(0, min(hi, last[axis])-max(lo, first[axis]))
        if not track and not shared:
            local_bends += sum(len(axes) == 2 for axes in axes_at.values())
    orientations = [(board["components"][n]["rot"] == 0) for n in datapath
                    if not board["components"][n]["kind"].startswith("cc_")]
    return {
        "main_datapath_reverse_flow_ratio": reverse/main if main else 0,
        "unrelated_region_wire_intrusion": intrusion,
        "local_wire_bend_count": local_bends,
        "bus_trunk_reuse_ratio": trunk_length/shared_length if shared_length else 0,
        "main_component_orientation_consistency": sum(orientations)/len(orientations) if orientations else 1,
        "trial_route_retention_ratio": (trace["retained_trial_route_segments"]/trace["trial_route_segments"]
                                        if trace.get("trial_route_segments") else None),
    }
