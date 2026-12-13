"""Read-back layout metrics with explicit physical definitions."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
import math
from statistics import mean, median

from .tc_geometry import layout_footprint
from .tc_layout_invariants import PORT_KINDS, footprint_bounds
from .tc_structure import AUXILIARY, Recognition
from .tc_topology import analyze_nets
from .tc_validation import layout_components, validate_layout


def _pct(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * fraction) - 1))
    return ordered[index]


def _unit_edges(points):
    result = set()
    for start, end in zip(points, points[1:]):
        dx = (end[0] > start[0]) - (end[0] < start[0])
        dy = (end[1] > start[1]) - (end[1] < start[1])
        for step in range(max(abs(end[0]-start[0]), abs(end[1]-start[1]))):
            point = start[0] + step * dx, start[1] + step * dy
            nxt = point[0] + dx, point[1] + dy
            result.add(tuple(sorted((point, nxt))))
    return result


def _wire_cells(points):
    result = set()
    for start, end in zip(points, points[1:]):
        dx = (end[0] > start[0]) - (end[0] < start[0])
        dy = (end[1] > start[1]) - (end[1] < start[1])
        for step in range(max(abs(end[0]-start[0]), abs(end[1]-start[1])) + 1):
            result.add((start[0] + step * dx, start[1] + step * dy))
    return result


@dataclass(frozen=True)
class _NetGeometry:
    net_id: int
    width: int
    driver: tuple[int, int]
    sinks: tuple[tuple[int, int], ...]
    edges: frozenset[tuple[tuple[int, int], tuple[int, int]]]
    adjacency: dict[tuple[int, int], frozenset[tuple[int, int]]]
    turns: int
    junctions: tuple[tuple[int, int], ...]

    @property
    def length(self):
        return len(self.edges)

    def shortest_steps(self, sink):
        dx, dy = abs(sink[0]-self.driver[0]), abs(sink[1]-self.driver[1])
        if any(a[0] != b[0] and a[1] != b[1] for a, b in self.edges):
            return max(dx, dy)
        return dx+dy


def _net_geometries(graph, board, *, geometry=None):
    if geometry is None:
        geometry = validate_layout(graph, board)
    components = layout_components(graph, board["components"])
    shapes = [layout_footprint(item["kind"], item["pos"], item["rot"])
              for item in components]
    drivers = {shape.output: index for index, shape in enumerate(shapes)
               if shape.output is not None}
    nets = analyze_nets(graph)
    grouped = defaultdict(list)
    for group in geometry.nets:
        owners = drivers.keys() & set(group["endpoints"])
        if len(owners) != 1:
            raise ValueError(f"Wire has no unique physical driver: {owners}")
        net_id = drivers[next(iter(owners))]
        grouped[net_id].extend(
            [tuple(tuple(point) for point in item["points"])
             for item in group["wires"]]
        )

    result = {}
    for net_id, records in sorted(grouped.items()):
        net = nets[net_id]
        edges = frozenset(edge for points in records for edge in _unit_edges(points))
        adjacency = defaultdict(set)
        for a, b in edges:
            adjacency[a].add(b)
            adjacency[b].add(a)
        junctions = tuple(sorted(point for point, links in adjacency.items()
                                 if len(links) > 2))
        turns = 0
        for point, links in adjacency.items():
            if len(links) != 2:
                continue
            first, second = sorted(links)
            if (first[0]+second[0], first[1]+second[1]) != (2*point[0], 2*point[1]):
                turns += 1
        result[net_id] = _NetGeometry(
            net_id,
            net.width,
            shapes[net_id].output,
            tuple(shapes[pin.node].inputs[pin.index] for pin in net.sinks),
            edges,
            {point: frozenset(links) for point, links in adjacency.items()},
            turns,
            junctions,
        )
    return result


def measure_physical_layout(graph, board) -> dict:
    """Measure final physical/read-back geometry with unambiguous definitions."""
    geometry = validate_layout(graph, board)
    components = layout_components(graph, board["components"])
    shapes = [layout_footprint(item["kind"], item["pos"], item["rot"])
              for item in components]
    body = set().union(*(shape.body for shape in shapes))
    pins = {point for shape in shapes for point in (*shape.inputs, *shape.outputs)}
    wire_cells = set()
    for item in board["wires"]:
        wire_cells.update(_wire_cells(item["points"]))
    occupied = body | pins | wire_cells
    nets = _net_geometries(graph, board)

    all_points = [point for shape in shapes
                  for point in (*shape.body, *shape.inputs, *shape.outputs)]
    core_shapes = [shape for component, shape in zip(components, shapes, strict=True)
                   if component["kind"] not in PORT_KINDS]
    core_points = [point for shape in core_shapes
                   for point in (*shape.body, *shape.inputs, *shape.outputs)]
    full_points = [*all_points, *wire_cells]

    def area(points):
        if not points:
            return None
        xs, ys = zip(*points)
        return (max(xs)-min(xs)+1) * (max(ys)-min(ys)+1)

    unavailable = {}
    if not all_points:
        unavailable["component_bbox_area"] = "no component geometry"
        unavailable["core_component_bbox_area"] = "no non-port component geometry"
    if not full_points:
        unavailable["full_circuit_bbox_area"] = "no physical geometry"

    return {
        "definitions": {
            "ports_included": True,
            "areas_use_verified_footprints": True,
            "bbox_area": "(max_x-min_x+1)*(max_y-min_y+1)",
            "physical_wire_length": "unique unit edges per physical net",
            "logical_bit_wire_length": "physical unit edges * driver net width",
        },
        "component_count": len(components),
        "core_component_count": len(core_shapes),
        "port_component_count": len(components)-len(core_shapes),
        "physical_net_count": len(nets),
        "component_bbox_area": area(all_points),
        "core_component_bbox_area": area(core_points),
        "full_circuit_bbox_area": area(full_points),
        "component_body_area": len(body),
        "pin_occupied_area": len(pins),
        "physical_wire_occupied_area": len(wire_cells),
        "total_occupied_area": len(occupied),
        "physical_wire_length": sum(net.length for net in nets.values()),
        "logical_bit_wire_length": sum(net.length * net.width for net in nets.values()),
        "wire_records": len(board["wires"]),
        "wire_turns": sum(net.turns for net in nets.values()),
        "connection_junctions": sum(len(net.junctions) for net in nets.values()),
        "branched_physical_nets": sum(bool(net.junctions) for net in nets.values()),
        "nonconnected_crossings": geometry.crossings,
        "unavailable": unavailable,
    }


def measure_local_directness(graph, board) -> dict:
    nets = _net_geometries(graph, board)
    distances = []
    detours = []
    lengths = []
    direct = turns = adjacent = 0
    for net in nets.values():
        if len(net.sinks) != 1:
            continue
        sink = net.sinks[0]
        distance = net.shortest_steps(sink)
        distances.append(distance)
        lengths.append(net.length)
        detours.append((net.length / distance - 1) if distance else None)
        direct += net.length == distance and net.turns == 0
        turns += net.turns
        adjacent += distance <= 2
    valid_detours = [value for value in detours if value is not None]
    unavailable = {}
    if not distances:
        unavailable["two_terminal_no_turn_ratio"] = "no two-terminal physical nets"
        unavailable["two_terminal_detour"] = "no two-terminal physical nets"

    auxiliary = []
    nets_by_id = analyze_nets(graph)
    for net_id, net in nets.items():
        if graph.nodes[net_id]["kind"] not in AUXILIARY:
            continue
        if not net.sinks:
            continue
        auxiliary.extend(
            abs(sink[0]-net.driver[0]) + abs(sink[1]-net.driver[1])
            for sink in net.sinks
        )
    return {
        "two_terminal_net_count": len(distances),
        "two_terminal_pin_distance_median": median(distances) if distances else None,
        "two_terminal_pin_distance_p90": _pct(distances, .9),
        "two_terminal_pin_distance_max": max(distances) if distances else None,
        "two_terminal_no_turn_ratio": direct / len(distances) if distances else None,
        "adjacent_component_direct_ratio": adjacent / len(distances) if distances else None,
        "two_terminal_detour_median": median(valid_detours) if valid_detours else None,
        "two_terminal_detour_p90": _pct(valid_detours, .9),
        "two_terminal_detour_max": max(valid_detours) if valid_detours else None,
        "two_terminal_wire_length_median": median(lengths) if lengths else None,
        "two_terminal_wire_length_p90": _pct(lengths, .9),
        "two_terminal_wire_length_max": max(lengths) if lengths else None,
        "auxiliary_service_distance_median": median(auxiliary) if auxiliary else None,
        "auxiliary_service_distance_max": max(auxiliary) if auxiliary else None,
        "unavailable": unavailable,
    }


def measure_networks(graph, board) -> dict[int, dict]:
    """Per-physical-net diagnostics used by the issue report."""
    nets = _net_geometries(graph, board)
    topology = analyze_nets(graph)
    rows = {}
    for net_id, net in sorted(nets.items()):
        distances = [net.shortest_steps(sink) for sink in net.sinks]
        distance = min(distances) if len(distances) == 1 else None
        rows[net_id] = {
            "net": net_id,
            "names": list(topology[net_id].names),
            "width": net.width,
            "source_kind": graph.nodes[net_id]["kind"],
            "two_terminal": len(net.sinks) == 1,
            "driver": list(net.driver),
            "sinks": [list(point) for point in net.sinks],
            "pin_distances": distances,
            "physical_length": net.length,
            "turns": net.turns,
            "junction_count": len(net.junctions),
            "detour": (
                net.length / distance - 1
                if distance else None
            ),
        }
    return rows


def _shortest_tree(net):
    queue = deque([net.driver])
    distances = {net.driver: 0}
    parents = {}
    while queue:
        point = queue.popleft()
        for nxt in sorted(net.adjacency.get(point, ())):
            if nxt in distances:
                continue
            distances[nxt] = distances[point] + 1
            parents[nxt] = point
            queue.append(nxt)
    return distances, parents


def measure_shared_organization(graph, board) -> dict:
    nets = _net_geometries(graph, board)
    shared = [net for net in nets.values() if len(net.sinks) > 1]
    trunk_length = branch_length = 0
    branch_access = []
    orientation_lengths = Counter()
    crossing_density = []
    unused_edges = 0
    consumer_regularity = []
    for net in shared:
        _, parents = _shortest_tree(net)
        usage = Counter()
        for sink in net.sinks:
            point = sink
            while point != net.driver and point in parents:
                previous = parents[point]
                usage[tuple(sorted((previous, point)))] += 1
                point = previous
        trunk_edges = {edge for edge, count in usage.items() if count > 1}
        used_edges = set(usage)
        trunk_length += len(trunk_edges)
        branch_length += len(used_edges - trunk_edges)
        unused_edges += len(net.edges - used_edges)
        if net.sinks:
            branch_access.append((len(used_edges)-len(trunk_edges)) / len(net.sinks))
        for a, b in trunk_edges:
            orientation_lengths["horizontal" if a[1] == b[1] else "vertical"] += 1
        if trunk_edges:
            axis = 0 if orientation_lengths.get("horizontal", 0) >= orientation_lengths.get("vertical", 0) else 1
            projections = sorted(point[axis] for point in net.sinks)
            if len(projections) >= 3 and max(projections) > min(projections):
                gaps = [b-a for a, b in zip(projections, projections[1:])]
                variability = mean(abs(gap-mean(gaps)) for gap in gaps) / max(1, mean(gaps))
                consumer_regularity.append(max(0, 1-variability))
        density = 0
        for other in shared:
            overlap = net.edges & other.edges
            density += len(overlap)
        crossing_density.append(density / max(1, len(net.edges)))
    total = sum(len(net.edges) for net in shared)
    total_orient = sum(orientation_lengths.values())
    return {
        "shared_net_count": len(shared),
        "trunk_length": trunk_length,
        "branch_length": branch_length,
        "trunk_to_branch_ratio": trunk_length / branch_length if branch_length else None,
        "branch_access_average": mean(branch_access) if branch_access else None,
        "trunk_orientation_consistency": (
            max(orientation_lengths.values()) / total_orient if total_orient else None
        ),
        "consumer_order_regularity": mean(consumer_regularity) if consumer_regularity else None,
        "shared_crossing_density": mean(crossing_density) if crossing_density else None,
        "unused_trunk_length": unused_edges,
        "shared_physical_length": total,
        "unavailable": (
            {} if shared else {"shared_net_count": "no multi-terminal physical nets"}
        ),
    }


def _structural_regions(graph, recognition: Recognition):
    candidates = [
        item for item in recognition.structures
        if item.kind in {
            "functional_region", "control_datapath", "mux_tree", "carry_chain",
            "register_bank", "repeat", "fork_join", "chain",
        }
        and item.nodes
    ]
    candidates.sort(key=lambda item: (len(item.nodes), item.kind, item.id))
    region_of = {}
    for item in candidates:
        for node in item.nodes:
            region_of.setdefault(node, f"{item.kind}:{item.id}")
    for node in graph.nodes:
        if node["kind"] not in PORT_KINDS:
            region_of.setdefault(node["id"], "flexible_logic")
    return region_of


def measure_functional_locality(graph, recognition, board) -> dict:
    components = layout_components(graph, board["components"])
    region_of = _structural_regions(graph, recognition)
    nets = _net_geometries(graph, board)
    topology_nets = analyze_nets(graph)
    internal = cross = 0
    distances = []
    for net_id, net in nets.items():
        regions = {region_of.get(net_id)}
        sink_regions = {
            region_of.get(pin_node)
            for pin_node in (pin.node for pin in topology_nets[net_id].sinks)
        }
        regions.update(sink_regions)
        if sink_regions and sink_regions <= {region_of.get(net_id)}:
            internal += net.length
        elif len(regions) > 1:
            cross += net.length
        for sink in net.sinks:
            distances.append(abs(sink[0]-net.driver[0]) + abs(sink[1]-net.driver[1]))
    return {
        "region_count": len(set(region_of.values())),
        "intra_region_wire_length": internal,
        "inter_region_wire_length": cross,
        "related_pin_distance_median": median(distances) if distances else None,
        "related_pin_distance_p90": _pct(distances, .9),
        "unavailable": {} if nets else {"functional_locality": "no physical nets"},
    }
