"""Electrical routing analysis using decoded pins and wire junctions."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass

from .tc_geometry import layout_footprint
from .tc_topology import analyze_nets, bus_groups
from .tc_validation import layout_components, validate_layout


def line_points(a, b):
    dx = (b[0] > a[0]) - (b[0] < a[0])
    dy = (b[1] > a[1]) - (b[1] < a[1])
    return [(a[0]+i*dx, a[1]+i*dy) for i in range(max(abs(b[0]-a[0]), abs(b[1]-a[1]))+1)]


@dataclass
class RoutingReadback:
    metrics: dict
    nets: dict
    wires: dict
    pairs: dict
    crossings: dict
    hotspots: dict
    geometry: object


def routing_roles(graph, net, regions, datapath=()):
    labels = set()
    source = graph.nodes[net.id]["kind"]
    loads = [graph.nodes[p.node]["kind"] for p in net.sinks]
    if source == "cc_input":
        labels.add("external_input")
    if "cc_output" in loads:
        labels.update(("external_output", "result_collection"))
    if net.role in {"CLOCK", "RESET"}:
        labels.add("clock_reset")
    if net.feedback:
        labels.add("feedback")
    decode_input = all(graph.nodes[p.node]["kind"] == "equal" and
                       any(graph.nodes[src]["kind"] == "constant"
                           for src in graph.nodes[p.node]["inputs"] if src != net.id)
                       for p in net.sinks)
    if (net.role in {"CONTROL", "ENABLE"} or decode_input or
            all(p.role in {"CONTROL", "ENABLE"} for p in net.sinks)):
        labels.add("control")
    if len(net.sinks) >= 3 and net.width > 1 and "control" not in labels:
        labels.add("shared_operand")
    if net.id in datapath:
        labels.add("main_datapath")
    region = regions.get(net.id)
    if region and any(regions.get(pin.node) != region for pin in net.sinks):
        labels.add("inter_region")
    if not labels:
        labels.add("local_connection")
    order = ("shared_operand", "clock_reset", "control", "feedback", "main_datapath",
             "result_collection", "external_input", "inter_region", "local_connection")
    return tuple(role for role in order if role in labels) + tuple(sorted(labels-set(order)))


def inspect_routes(graph, board, context):
    geometry = validate_layout(graph, board)
    comps = layout_components(graph, board["components"])
    shapes = [layout_footprint(c["kind"], c["pos"], c["rot"]) for c in comps]
    drivers = {shape.output: i for i, shape in enumerate(shapes) if shape.output is not None}
    topo = analyze_nets(graph)
    region_of = context.get("region_of", {})
    boxes = context.get("regions", {})
    legacy = context.get("legacy_roles", {})
    per_net, wires, edges_by_axis = {}, {}, ({}, {})
    for group in geometry.nets:
        driver, = sorted(group["endpoints"] & drivers.keys())
        net_id = drivers[driver]
        info = topo[net_id]
        targets = [shapes[pin.node].inputs[pin.index] for pin in info.sinks]
        connected_regions = {region_of.get(net_id), *(region_of.get(pin.node) for pin in info.sinks)}
        adjacent = defaultdict(set)
        edges = set()
        for wire in group["wires"]:
            for start,end in zip(wire["points"],wire["points"][1:]):
                axis = int(start[0] == end[0])
                cells = line_points(start,end)
                if start[0] == end[0] or start[1] == end[1]:
                    edges_by_axis[axis].update(dict.fromkeys(cells, net_id))
                for a,b in zip(cells,cells[1:]):
                    edges.add(tuple(sorted((a,b))))
                    adjacent[a].add(b)
                    adjacent[b].add(a)
        queue, parents, dist = deque([driver]), {}, {driver: 0}
        while queue:
            point = queue.popleft()
            for nxt in sorted(adjacent[point]):
                if nxt not in dist:
                    queue.append(nxt)
                    parents[nxt] = point
                    dist[nxt] = dist[point]+1
        usage = Counter()
        for target in targets:
            point = target
            while point != driver:
                prev = parents[point]
                usage[tuple(sorted((prev, point)))] += 1
                point = prev
        traversed = set()
        intrusion = 0
        semantic_boxes = [(name, box) for name,box in boxes.items()
                          if "Boundary" not in name and name != "Internal Datapath"]
        for a,b in edges:
            entries = {name for name,(x0,y0,x1,y1) in semantic_boxes
                       if x0 <= a[0] <= x1 and x0 <= b[0] <= x1
                       and y0 <= a[1] <= y1 and y0 <= b[1] <= y1}
            traversed.update(entries)
            intrusion += bool(entries-connected_regions)
        horizontal = sum(a[1] == b[1] for a,b in edges)
        junctions = sorted(point for point, links in adjacent.items() if len(links) > 2)
        bends = sum(len({p[0] == point[0] for p in links}) == 2 for point,links in adjacent.items())
        wires[net_id] = group["wires"]
        per_net[net_id] = {
            "net": net_id, "names": info.names, "width": info.width, "driver": driver,
            "source_node": net_id, "sinks": [{"node": p.node, "pin": p.index, "point": t}
                                            for p,t in zip(info.sinks,targets,strict=True)],
            "roles": routing_roles(graph, info, region_of, context.get("datapath", ())),
            "length": len(edges), "horizontal": horizontal, "vertical": len(edges)-horizontal,
            "bends": bends, "branches": len(junctions), "junctions": junctions,
            "crossings": 0, "crosses_with": {}, "regions": sorted(traversed),
            "reverse_length": (0 if info.feedback else
                               sum(a[1] == b[1] and dist.get(a, 0) > dist.get(b, 0) for a,b in edges)),
            "shared_length": sum(count > 1 for count in usage.values()),
            "unrelated_intrusion": intrusion,
            "direct_sinks": sum((d[0] == driver[0] or d[1] == driver[1] or
                                 abs(d[0]-driver[0]) == abs(d[1]-driver[1])) and
                                dist[d] == max(abs(d[0]-driver[0]), abs(d[1]-driver[1])) for d in targets),
        }
    h,v = edges_by_axis
    crossings, pairs = {}, Counter()
    for point in sorted(h.keys() & v.keys()):
        if h[point] == v[point]:
            continue
        pair = tuple(sorted((h[point],v[point])))
        crossings[point] = pair
        pairs[pair] += 1
    assert len(crossings) == geometry.crossings
    for (a,b), count in sorted(pairs.items()):
        for net,other in ((a,b),(b,a)):
            per_net[net]["crossings"] += count
            per_net[net]["crosses_with"][other] = count
    hotspots = Counter((x//25*25,y//25*25) for x,y in crossings)
    a,b = (next((n for n, v in per_net.items() if label in v["names"] and
                 graph.nodes[n]["kind"] == "cc_input"), None) for label in ("a","b"))
    shared = [n for n in per_net.values() if len(n["sinks"]) > 1]
    metrics = {
        "component_count": len(board["components"]), "wire_records": len(board["wires"]),
        "layout_area": geometry.bounds[0]*geometry.bounds[1],
        "wire_length": geometry.length, "unique_wire_length": sum(n["length"] for n in per_net.values()),
        "wire_crossing_count": geometry.crossings, "wire_bend_count": geometry.bends,
        "repeated_net_pair_crossings": sum(count-1 for count in pairs.values()),
        "inter_region_crossings": sum(count for (u,v),count in pairs.items()
                                     if legacy.get(u) == legacy.get(v) == "Inter-region Channel"),
        "semantic_inter_region_crossings": sum(count for (u,v),count in pairs.items()
                                              if "inter_region" in per_net[u]["roles"] and
                                              "inter_region" in per_net[v]["roles"]),
        "operand_a_crossings": per_net[a]["crossings"] if a is not None else None,
        "operand_b_crossings": per_net[b]["crossings"] if b is not None else None,
        "operand_a_b_crossings": pairs[tuple(sorted((a,b)))] if a is not None and b is not None else None,
        "direct_connection_ratio": sum(n["direct_sinks"] for n in per_net.values()) /
                                   max(1, sum(len(n["sinks"]) for n in per_net.values())),
        "reverse_flow_length": sum(n["reverse_length"] for n in per_net.values()),
        "main_datapath_reverse_dependencies": sum(
            n["driver"][0] > sink["point"][0] for n in per_net.values()
            if n["net"] in context.get("datapath", ()) and
            not {"feedback", "control", "clock_reset"}.intersection(n["roles"])
            for sink in n["sinks"] if sink["node"] in context.get("datapath", ())
        ),
        "bus_trunk_reuse_ratio": sum(n["shared_length"] for n in shared) /
                                max(1, sum(n["length"] for n in shared)),
        "unrelated_region_intrusion": sum(n["unrelated_intrusion"] for n in per_net.values()),
        "same_net_branch_junctions": sum(n["branches"] for n in per_net.values()),
        "illegal_contacts": 0, "duplicate_edges": geometry.length-sum(n["length"] for n in per_net.values()),
        "logical_bus_count": len(bus_groups(topo)),
    }
    return RoutingReadback(metrics, per_net, wires, dict(pairs), crossings, dict(hotspots), geometry)

