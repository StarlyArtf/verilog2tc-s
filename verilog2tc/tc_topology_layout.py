"""Adaptive topology-driven layout with compact structural materialization."""

from collections import defaultdict
from dataclasses import dataclass, replace
from types import SimpleNamespace

from .tc_region_inference import local_distance, region_neighbors
from .tc_search_budget import PhaseTimeout, budget_entry, checkpoint, timed
from .tc_affinity import AffinityLevel, build_affinity_plan, organize_affinity_groups
from .tc_affinity_placement import (
    affinity_metrics, component_area, describe_groups, escape_conflicts, propose_affinity_geometry,
)

from .tc_binary import build_nets
from .tc_pin_placement import PinCandidate, PlacementState, generate_pin_candidates
from .tc_floorplan import plan
from .tc_geometry import footprint
from .tc_layout_config import LayoutConfig
from .tc_layout_invariants import check_invariants, mandatory_failures, pin_escape, port_order
from .tc_network_topology import NetworkTopology, analyze_network_topology
from .tc_pattern_layout import (
    generate_local_pattern_candidates,
    generate_pattern_candidates,
)
from .tc_pattern_geometry import (
    apply_structure_aware_geometry,
    extract_rigid_geometry_scopes,
)
from .tc_signal_geometry import PlannedSkeleton, SkeletonMap, build_skeletons
from .tc_spacing import SpacingPlan
from .tc_structure import recognize
from .tc_topology import analyze_nets
from .tc_topology_patterns import (
    extract_topology_patterns,
    resolve_pattern_ownership,
)


@dataclass
class TopologyLayoutResult:
    positions: dict[int, tuple[int, int]]
    rotations: dict[int, int]
    wires: list[dict]
    decisions: list[dict]
    trace: dict
    metrics: dict
    strategy: str


class TopologyRouteFailure(RuntimeError):
    """A failed legal route with the physical nets that could not complete."""

    def __init__(self, failed_nets, router=None):
        self.failed_nets = tuple(failed_nets)
        self.router = router
        super().__init__(
            f"Topology route failed with {len(self.failed_nets)} unresolved nets"
        )


def _extent(graph, node):
    kind = graph.nodes[node]["kind"]
    shape = footprint(kind, (0, 0), 0)
    points = (*shape.body, *shape.inputs, *shape.outputs)
    xs = [x for x, _ in points]
    ys = [y for _, y in points]
    return min(xs), min(ys), max(xs), max(ys)


def _port_rows(port_count):
    if not port_count:
        return []
    return [index * 8 for index in range(port_count)]


def _place_ports(graph, positions):
    from .tc_pin_map import pin_plan
    if interface := pin_plan(graph):
        return interface.place(dict(positions), margin=8)
    internal = [
        positions[node] for node in positions
        if graph.nodes[node]["kind"] not in {"cc_input", "cc_output"}
    ]
    if not internal:
        result = dict(positions)
        for kind, x in (("cc_input", 0), ("cc_output", 24)):
            ports = [
                node["id"] for node in graph.nodes if node["kind"] == kind
            ]
            rows = _port_rows(len(ports))
            for node, row in zip(ports, rows):
                result[node] = (x, row)
        return result
    internal_shapes = [
        footprint(graph.nodes[node]["kind"], positions[node])
        for node in positions
        if graph.nodes[node]["kind"] not in {"cc_input", "cc_output"}
    ]
    xs = [point[0] for shape in internal_shapes for point in (*shape.body, *shape.inputs, *shape.outputs)]
    ys = [point[1] for shape in internal_shapes for point in (*shape.body, *shape.inputs, *shape.outputs)]
    # Keep only the verified two-cell access gap. A larger fixed boundary
    # offset turns local compaction into global padding after inner logic
    # moves toward the interface.
    left, right = min(xs) - 8, max(xs) + 8
    center = (min(ys) + max(ys)) // 2
    result = dict(positions)
    for kind, x in (("cc_input", left), ("cc_output", right)):
        ports = [
            node["id"] for node in graph.nodes if node["kind"] == kind
        ]
        rows = _port_rows(len(ports))
        offset = center - (rows[-1] // 2 if rows else 0)
        for node, row in zip(ports, rows):
            result[node] = (x, offset + row)
    return result


def _spacing_floorplan(graph):
    """Abstract one-column-per-depth geometry used before connectivity layout."""
    levels = {}
    for node in graph.topo_order():
        item = graph.nodes[node]
        if item["kind"] == "cc_input":
            level = 0
        elif item["inputs"]:
            level = 1 + max(levels[source] for source in item["inputs"])
        else:
            level = 0
        levels[node] = level
    rows = defaultdict(int)
    slots = {}
    for node in sorted(levels, key=lambda item: (levels[item], item)):
        level = levels[node]
        slots[node] = (level, rows[level])
        rows[level] += 1
    return SimpleNamespace(slots=slots, region_of={})


def materialize_floorplan(
    graph, floorplan, topology: NetworkTopology | None = None, *, min_gap: int = 1,
    spacing: SpacingPlan | None = None,
) -> dict[int, tuple[int, int]]:
    """Turn abstract structure slots into compact measured-footprint geometry."""
    if min_gap < 1:
        raise ValueError("min_gap must be positive")
    slots = floorplan.slots
    if set(slots) != set(range(len(graph.nodes))):
        raise ValueError("Floorplan must place every graph node exactly once")
    columns = sorted({x for x, _ in slots.values()})
    rows = sorted({y for _, y in slots.values()})
    column_index = {value: index for index, value in enumerate(columns)}
    row_index = {value: index for index, value in enumerate(rows)}
    extents = {node: _extent(graph, node) for node in slots}

    column_sizes = [0] * len(columns)
    row_sizes = [0] * len(rows)
    for node, (x, y) in slots.items():
        x0, y0, x1, y1 = extents[node]
        column_sizes[column_index[x]] = max(column_sizes[column_index[x]], x1 - x0 + 1)
        row_sizes[row_index[y]] = max(row_sizes[row_index[y]], y1 - y0 + 1)

    column_start = []
    cursor = 0
    for index, size in enumerate(column_sizes):
        column_start.append(cursor)
        cursor += size + (
            spacing.gap(0, index) if spacing is not None and index < len(column_sizes)-1
            else min_gap
        )
    row_start = []
    cursor = 0
    for index, size in enumerate(row_sizes):
        row_start.append(cursor)
        cursor += size + (
            spacing.gap(1, index) if spacing is not None and index < len(row_sizes)-1
            else min_gap
        )

    from .tc_pin_map import pin_plan
    if pin_plan(graph):
        from .tc_channels import _equalize
        if len(graph.nodes) > 128 and (floorplan.equidistant_x or floorplan.equidistant_y):
            # Preserve rigid relative shapes when a boundary-driven floorplan
            # combines multiple repeated groups on the same rows.
            from .tc_workshop import SIDE
            px = min(20, (SIDE - 64) // len(columns))
            py = min(16, (SIDE - 44) // len(rows))
            if px >= max(column_sizes) and py >= max(row_sizes):
                return _place_ports(graph, {n: (column_index[x]*px, row_index[y]*py)
                                            for n, (x, y) in slots.items()})
        for starts, groups in ((column_start, floorplan.equidistant_x),
                               (row_start, floorplan.equidistant_y)):
            gaps = _equalize([b - a for a, b in zip(starts, starts[1:])] + [0], groups)
            for i in range(1, len(starts)):
                starts[i] = starts[i-1]+gaps[i-1]
    positions = {}
    for node, (x, y) in slots.items():
        x0, y0, _, _ = extents[node]
        positions[node] = (
            column_start[column_index[x]] - x0,
            row_start[row_index[y]] - y0,
        )
    return _place_ports(graph, positions)


def _copy_rigid_shapes(graph, positions, recognition):
    """Copy the most common proven rigid shape from its abstract structure tree."""
    from collections import Counter

    result = dict(positions)
    todo = [recognition.root]
    while todo:
        item = todo.pop()
        field = (
            "slices" if item.kind == "carry_chain"
            else "instances" if item.kind == "repeat"
            else None
        )
        if field is not None:
            groups = [tuple(group) for group in item.hints.get(field, ())]
            shapes = []
            for group in groups:
                base_x, base_y = result[group[0]]
                shapes.append(tuple(
                    (result[node][0] - base_x, result[node][1] - base_y)
                    for node in group
                ))
            if shapes:
                master = Counter(shapes).most_common(1)[0][0]
                for group in groups:
                    base_x, base_y = result[group[0]]
                    for node, (dx, dy) in zip(group, master, strict=True):
                        result[node] = base_x + dx, base_y + dy
        todo.extend(item.children)
    return result


def _locked_nodes(recognition):
    locked = set()
    todo = [recognition.root]
    while todo:
        item = todo.pop()
        if item.kind in {"carry_chain", "repeat", "register_bank"}:
            locked.update(item.nodes)
        todo.extend(item.children)
    return locked


def _route_positions(graph, positions, rotations, config, *, pad=6, seed_wires=()):
    from .tc_route import MazeRouter, build_tc_comps
    from .tc_workshop import require_size, bounds

    from .tc_pin_map import pin_plan
    if interface := pin_plan(graph):
        interface.place(positions, rotations=rotations, margin=8)
    if config.canvas_target == "foundry":
        require_size(bounds(build_tc_comps(graph, positions, rotations=rotations), ()))
    router = MazeRouter(
        graph, positions, pad=pad, config=config, nets=analyze_nets(graph),
        rotations=rotations,
    )
    seeded = router.seed_trial_wires(seed_wires)
    ok, failed = router.route_all(config.routing.ripup_iterations)
    if not ok:
        raise TopologyRouteFailure(router.failed_nets, router)
    router.refine_schematic_routes(min(config.layout.placement_iterations,
                                       config.routing.ripup_iterations))
    return router.export_wires(), {
        "route_failed_nets": 0,
        "route_refinement": True,
        "routing_seed_segments": len(seeded),
    }


def _require_geometry(graph, recognition, positions):
    failures = mandatory_failures(check_invariants(graph, recognition, positions))
    if failures:
        raise RuntimeError(
            "Topology layout violated mandatory structure invariants: "
            + ", ".join(f"{item.structure_id}:{item.name}" for item in failures)
        )


def _near_failed_pins(router, floorplan, failed):
    """Prefer a seam next to a blocked sink, then one near its driver."""
    slots = floorplan.slots
    indices = [{v: i for i, v in enumerate(sorted({p[a] for p in slots.values()}))}
               for a in (0, 1)]
    votes = defaultdict(int)
    for net in failed:
        target = router.failed_target.get(net)
        for pin in router.nets[net].sinks:
            if target and router.footprints[pin.node].inputs[pin.index] != target:
                continue
            for axis, index in enumerate(indices):
                a, b = index[slots[net][axis]], index[slots[pin.node][axis]]
                if a != b:
                    votes[axis, b - int(a < b)] += 2
                    votes[axis, a - int(b < a)] += 1
    return sorted(votes, key=lambda key: (-votes[key], key))


def _retain_translated_trees(previous, router, failed):
    """Keep whole, electrically complete trees only when all pins translate together."""
    locked = set()
    for net, paths in previous.net_paths.items():
        if not paths or net in failed:
            continue
        nodes = [net, *(pin.node for pin in previous.nets[net].sinks)]
        shifts = {(router.positions[n][0]-previous.positions[n][0],
                   router.positions[n][1]-previous.positions[n][1]) for n in nodes}
        if len(shifts) != 1:
            continue
        dx, dy = shifts.pop()
        moved = [[(x+dx, y+dy) for x, y in path] for path in paths]
        if all(router._can_commit(net, path) for path in moved):
            for path in moved:
                router._commit_vertices(net, path)
            locked.add(net)
    return locked


def _repair_large_spacing(graph, floorplan, rotations, config, spacing, topology,
                          recognition, failure, events):
    """Trial independent gap changes, never replacing the baseline on a failed attempt."""
    from copy import deepcopy
    from .tc_route import MazeRouter, build_tc_comps
    from .tc_validation import validate_layout
    from .tc_workshop import require_size
    from .tc_floorplan import schematic_bounds

    previous = failure.router
    if previous is None:
        raise failure
    failed = set(failure.failed_nets)
    if len(failed) > config.placement.candidate_limit:
        raise failure
    remaining = config.routing.search_budget
    scopes = extract_rigid_geometry_scopes(recognition)
    seams = _near_failed_pins(previous, floorplan, failed)
    for axis, boundary in seams[:config.optimization.local_refinement_iterations]:
        checkpoint()
        if remaining <= 0:
            break
        event = dict(failed_nets=sorted(failed), expanded=[[axis, boundary]], accepted=False)
        events.append(event)
        trial = deepcopy(spacing)
        trial.expand(axis, boundary, max(1, config.routing.wire_spacing), "local congestion")
        try:
            positions = materialize_floorplan(graph, floorplan, topology, spacing=trial)
            positions = _copy_rigid_shapes(graph, positions, recognition)
            positions, _ = apply_structure_aware_geometry(positions, scopes)
            _require_geometry(graph, recognition, positions)
            if positions == previous.positions:
                event["reason"] = "unchanged geometry"
                continue
            require_size(schematic_bounds(graph, positions, config, rotations), target=config.canvas_target)
            router = MazeRouter(graph, positions, pad=6, config=config,
                                nets=recognition.nets, rotations=rotations)
            locked = _retain_translated_trees(previous, router, failed)
            active = set(recognition.nets) - locked
            event.update(retained=len(locked), affected=sorted(active))
            if not locked or len(active) > config.placement.candidate_limit:
                event["reason"] = "local net limit"
                continue
            event["rerouted"] = sorted(active)
            router.expansion_limit = remaining
            ok, _ = router.route_all(config.routing.ripup_iterations, locked_nets=locked,
                                     active_nets=active, fanout_first=True)
            remaining -= router.search_expansions
            event.update(expansions=router.search_expansions, remaining=remaining)
            if not ok:
                event["reason"] = "unresolved nets"
                continue
            wires = router.export_wires()
            parts = build_tc_comps(graph, positions, rotations=rotations)
            validate_layout(graph, {"components": parts, "wires": wires})
            require_size(schematic_bounds(graph, positions, config, rotations, wires),
                         target=config.canvas_target)
        except (AssertionError, RuntimeError, ValueError) as error:
            event["reason"] = str(error)
            continue
        event["accepted"] = True
        return positions, wires, trial
    raise failure


def _route_with_spacing(
    graph, floorplan, rotations, config, spacing, topology, *,
    route_fn=None, seed_wires=(),
):
    """Try local expansion for failed nets before giving the route up."""
    route_fn = route_fn or _route_positions
    positions = materialize_floorplan(
        graph, floorplan, topology, spacing=spacing,
    )
    recognition = recognize(graph)
    scopes = extract_rigid_geometry_scopes(recognition)
    events = []
    attempts = config.optimization.local_refinement_iterations + 1
    for _ in range(attempts):
        positions, _ = apply_structure_aware_geometry(positions, scopes)
        _require_geometry(graph, recognition, positions)
        try:
            wires, trace = route_fn(
                graph, positions, rotations, config, seed_wires=seed_wires,
            )
            return positions, wires, trace, events
        except TopologyRouteFailure as error:
            changed = spacing.expand_for_failed_nets(
                error.failed_nets, floorplan, graph,
            )
            events.append({
                "failed_nets": list(error.failed_nets),
                "expanded": [list(item) for item in changed],
            })
            if not changed:
                raise
            positions = materialize_floorplan(
                graph, floorplan, topology, spacing=spacing,
            )
            positions = _place_ports(graph, positions)
    raise TopologyRouteFailure(
        tuple(sorted({net for event in events for net in event["failed_nets"]}))
    )


@timed("refinement")
def _contract_with_spacing(
    graph, floorplan, rotations, config, spacing, topology, *,
    route_fn=None, seed_wires=(), accept=None, recognition=None,
):
    """Release one surplus local boundary at a time with route rollback."""
    route_fn = route_fn or _route_positions
    attempts = config.optimization.local_refinement_iterations
    recognition = recognition or recognize(graph)
    decisions = [
        decision for decision in spacing.snapshot()
        if decision.actual > decision.minimum
    ]
    events = []
    for decision in decisions[:attempts]:
        previous = decision.actual
        spacing.contract(
            decision.axis, decision.boundary, decision.minimum,
            "released local demand",
        )
        positions = materialize_floorplan(
            graph, floorplan, topology, spacing=spacing,
        )
        positions = _place_ports(graph, positions)
        try:
            if mandatory_failures(check_invariants(graph, recognition, positions)):
                raise TopologyRouteFailure(())
            wires, trace = route_fn(
                graph, positions, rotations, config, seed_wires=seed_wires,
            )
            if accept is not None and not accept(positions, wires, trace):
                raise TopologyRouteFailure(())
        except TopologyRouteFailure:
            spacing.expand(
                decision.axis, decision.boundary,
                previous - spacing.gap(decision.axis, decision.boundary),
                "contraction rolled back",
            )
            continue
        events.append({
            "axis": decision.axis,
            "boundary": decision.boundary,
            "from": previous,
            "to": spacing.gap(decision.axis, decision.boundary),
        })
        return positions, wires, trace, events
    raise TopologyRouteFailure(())


def _label_wires(graph, positions, rotations, wires):
    """Restore logical net ownership after MazeRouter's grouped export."""
    drivers = {}
    for node in graph.nodes:
        net_id = node["id"]
        shape = footprint(node["kind"], positions[net_id], rotations.get(net_id, 0))
        if shape.output is not None:
            drivers[shape.output] = net_id
    labeled = []
    for group in build_nets(wires):
        owners = {
            drivers[point] for point in group["endpoints"] if point in drivers
        }
        if not owners:
            continue
        if len(owners) != 1:
            raise RuntimeError(
                f"Cannot recover unique net ownership for endpoints {sorted(group['endpoints'])[:8]}"
            )
        net_id = next(iter(owners))
        labeled.extend({**wire, "net_id": net_id} for wire in group["wires"])
    return labeled


def _path_cost(points):
    length = sum(
        abs(b[0] - a[0]) + abs(b[1] - a[1])
        for a, b in zip(points, points[1:])
    )
    return length, max(0, len(points) - 2)


def placement_candidate_cost(
    *, routed, shift, wire_length, wire_bends, area_delta, alignment,
):
    """Joint local-route and global-space objective for one candidate."""
    return (
        (0 if routed else 500)
        + shift * 8
        + wire_length
        + wire_bends * 16
        + max(0, area_delta) * 8
        - max(0, -area_delta) * 2
        - alignment * 3
    )


def _layout_area(graph, positions):
    points = []
    for node, (x, y) in positions.items():
        x0, y0, x1, y1 = _extent(graph, node)
        points.extend(((x + x0, y + y0), (x + x1, y + y1)))
    if not points:
        return 0
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    return (max(xs) - min(xs) + 1) * (max(ys) - min(ys) + 1)


def _skeleton_candidates(state, graph, node, skeletons):
    if not state.config.placement.skeleton_attachment:
        return []
    kind = graph.nodes[node]["kind"]
    result = []
    for net_id, skeleton in skeletons.items():
        net = state.nets.get(net_id)
        if net is None:
            continue
        own_roles = [(pin.index, "input") for pin in net.sinks if pin.node == node]
        if net.id == node and net.sinks:
            own_roles.extend(
                (pin.index, "input") for pin in net.sinks
                if pin.node != node and pin.node in state.positions
            )
        if not own_roles and all(pin.node != node for pin in net.sinks):
            continue
        for access in sorted(skeleton.access_points)[
            :state.config.topology.skeleton_access_limit
        ]:
            for rotation in (range(4) if state.config.placement.allow_rotations else (0,)):
                shape = footprint(kind, (0, 0), rotation)
                if net.id == node:
                    own = shape.output
                    if own is None:
                        continue
                    for dx, dy in ((1, 0), (0, 1), (-1, 0), (0, -1)):
                        point = access[0] + dx, access[1] + dy
                        position = point[0] - own[0], point[1] - own[1]
                        if state.can_place(node, position, rotation):
                            result.append(PinCandidate(position, rotation, "skeleton_access"))
                else:
                    for index, _ in own_roles:
                        own = shape.inputs[index]
                        for dx, dy in ((1, 0), (0, 1), (-1, 0), (0, -1)):
                            point = access[0] + dx, access[1] + dy
                            position = point[0] - own[0], point[1] - own[1]
                            if state.can_place(node, position, rotation):
                                result.append(PinCandidate(position, rotation, "skeleton_access"))
    return list(dict.fromkeys(result))[
        :state.config.topology.skeleton_candidate_limit
    ]


def _shared_alignment_bonus(graph, topology, node, position):
    profile = topology.profiles.get(node)
    if profile is None or not profile.repeated:
        return 0
    partners = [
        other for other, other_profile in topology.profiles.items()
        if other != node and other_profile.repeated_group == profile.repeated_group
    ]
    if not partners:
        return 0
    return 1


@dataclass(frozen=True)
class DrivenCandidate:
    position: tuple[int, int]
    rotation: int
    strategy: str
    nets: tuple[int, ...] = ()
    targets: tuple[tuple[int, int], ...] = ()


def _create_planned_skeletons(graph, positions, topology, pitch):
    planned = {}
    events = []
    for net_id in sorted(topology.skeletons):
        net = topology.profiles[net_id].net
        driver = net.id
        if driver not in positions:
            continue
        profile = topology.profiles[net_id]
        shape = footprint(graph.nodes[driver]["kind"], positions[driver])
        source = shape.output
        if source is None:
            continue
        shared_parallel = (
            profile.shared_group is not None
            and len(topology.groups) > 0
            and any(net_id in group and len(group) > 1 for group in topology.groups)
        )
        vertical = not shared_parallel and len(net.sinks) >= 3
        if vertical:
            lane = source[0] + 4
            start = source[1] - min(4, len(net.sinks) // 2) * pitch
            end = start + 4 * pitch
        else:
            lane = source[1]
            start = source[0] + 1
            end = start + 4 * pitch
        plan = PlannedSkeleton(
            net_id, profile.repeated_group, lane, start, end,
            ((driver, source),), vertical,
        )
        planned[net_id] = plan
        events.append({
            "action": "create",
            "net": net_id,
            "component": driver,
            "vertical": vertical,
            "start": list(plan.points[0]),
            "end": list(plan.points[1]),
        })
    return planned, events


def _planned_skeleton_wires(graph, positions, planned):
    wires = []
    for net_id, plan in sorted(planned.items()):
        source = plan.taps[0][1]
        color = 4 if topology_width(graph, net_id) == 1 else 2
        if plan.vertical:
            if plan.start < source[1]:
                wires.append({
                    "net_id": net_id, "start": (plan.lane, plan.start),
                    "end": (plan.lane, source[1]),
                    "points": [(plan.lane, plan.start), (plan.lane, source[1])],
                    "comment": "", "color": color,
                })
            if source[1] < plan.end:
                wires.append({
                    "net_id": net_id, "start": (plan.lane, source[1]),
                    "end": (plan.lane, plan.end),
                    "points": [(plan.lane, source[1]), (plan.lane, plan.end)],
                    "comment": "", "color": color,
                })
            if source != (plan.lane, source[1]):
                wires.append({
                    "net_id": net_id, "start": source,
                    "end": (plan.lane, source[1]),
                    "points": [source, (plan.lane, source[1])],
                    "comment": "", "color": color,
                })
        else:
            start = plan.points[0]
            if source != start:
                wires.append({
                    "net_id": net_id, "start": source, "end": start,
                    "points": [source, start], "comment": "", "color": color,
                })
            wires.append({
                "net_id": net_id, "start": start, "end": plan.points[1],
                "points": [start, plan.points[1]], "comment": "", "color": color,
            })
        for node, tap in plan.taps[1:]:
            trunk = (plan.lane, tap[1]) if plan.vertical else (tap[0], plan.lane)
            if tap == trunk:
                continue
            if tap[0] == trunk[0]:
                points = [trunk, tap]
            elif tap[1] == trunk[1]:
                points = [trunk, tap]
            else:
                points = [trunk, (tap[0], trunk[1]), tap]
            wires.append({
                "net_id": net_id, "start": points[0], "end": points[-1],
                "points": points, "comment": "", "color": color,
            })
    return wires


def topology_width(graph, net_id):
    return graph.nodes[net_id]["out_bits"]


def _attach_through_skeletons(state, graph, node, candidate, planned):
    """Attach real component pins to the current planned skeleton geometry."""
    wires = list(state.wires)
    shape = footprint(graph.nodes[node]["kind"], candidate.position, candidate.rotation)
    for net_id, target in zip(candidate.nets, candidate.targets, strict=True):
        plan = planned[net_id]
        indices = [
            pin.index for pin in state.nets[net_id].sinks
            if pin.node == node
        ]
        if not indices:
            continue
        actual = shape.inputs[indices[0]]
        trunk = (plan.lane, target[1]) if plan.vertical else (target[0], plan.lane)
        if actual == trunk:
            continue
        if actual[0] == trunk[0]:
            points = [trunk, (trunk[0], actual[1]), actual]
        elif actual[1] == trunk[1]:
            points = [trunk, actual]
        else:
            points = [trunk, (actual[0], trunk[1]), actual]
        points = list(dict.fromkeys(points))
        if len(points) < 2:
            continue
        wires.append({
            "net_id": net_id,
            "start": points[0],
            "end": points[-1],
            "points": points,
            "comment": "",
            "color": 4 if topology_width(graph, net_id) == 1 else 2,
        })
    if not state.begin_transaction()._route_legal(wires):
        return False
    state.wires = wires
    state._wire_cells = set().union(*(_wire_cells(wire["points"]) for wire in wires))
    return True


def _wire_cells(points):
    cells = set()
    for start, end in zip(points, points[1:]):
        dx = (end[0] > start[0]) - (end[0] < start[0])
        dy = (end[1] > start[1]) - (end[1] < start[1])
        cells.update(
            (start[0] + step * dx, start[1] + step * dy)
            for step in range(abs(end[0] - start[0]) + abs(end[1] - start[1]) + 1)
        )
    return cells


def _source_positions(graph, topology, pitch):
    positions = {}
    events = []
    inputs = port_order(graph.nodes, "cc_input")
    for index, node in enumerate(inputs):
        positions[node] = (0, index * max(8, pitch))
        events.append({"action": "place_source", "component": node, "strategy": "boundary_source"})
    no_input = [
        node["id"] for node in graph.nodes
        if node["id"] not in positions
        and node["kind"] not in {"cc_output", "decoder_pin"}
        and not node["inputs"]
    ]
    for index, node in enumerate(sorted(no_input)):
        positions[node] = (0, (len(inputs) + index) * max(8, pitch))
        events.append({"action": "place_source", "component": node, "strategy": "local_source"})
    return positions, events


def _desired_skeleton_point(plan, consumer_index, pitch):
    if plan.vertical:
        source = next((point for node, point in plan.taps if node == plan.net_id),
                      (plan.lane, (plan.start + plan.end) // 2))
        magnitude = ((consumer_index + 1) // 2) * pitch
        direction = 1 if consumer_index % 2 else -1
        return plan.lane + 4, source[1] + direction * magnitude
    return plan.start + (consumer_index + 1) * pitch, plan.lane


def _driven_candidates(state, graph, node, planned, counts, pitch, topology):
    net = state.nets.get(node)
    own_sink = bool(net)
    incident = []
    for source in graph.nodes[node]["inputs"]:
        if source in planned:
            incident.append(source)
    incident = list(dict.fromkeys(incident))
    if not incident:
        return []
    kind = graph.nodes[node]["kind"]
    result = []
    if len(incident) >= 2:
        accesses = [
            _desired_skeleton_point(planned[net_id], counts.get(net_id, 0), pitch)
            for net_id in incident
        ]
        for rotation in (0,):
            shape = footprint(kind, (0, 0), rotation)
            sink_indices = {
                source: [
                    pin.index for pin in topology.profiles[source].net.sinks
                    if pin.node == node
                ]
                for source in incident
            }
            anchors = []
            for source, access in zip(incident, accesses, strict=True):
                index = sink_indices[source][0]
                own = shape.inputs[index]
                anchors.append((access[0] - own[0], access[1] - own[1]))
            x = round(sum(point[0] for point in anchors) / len(anchors))
            y = round(sum(point[1] for point in anchors) / len(anchors))
            if state.can_place(node, (x, y), rotation):
                result.append(DrivenCandidate(
                    (x, y), rotation, "multi_skeleton_access",
                    tuple(incident), tuple(accesses),
                ))
    for source, cap in tuple(planned.items()):
        if source not in incident:
            continue
        sink_indices = [
            pin.index for pin in topology.profiles[source].net.sinks
            if pin.node == node
        ]
        if not sink_indices:
            continue
        access = _desired_skeleton_point(cap, counts.get(source, 0), pitch)
        for rotation in ((0, 1, 3) if state.config.placement.allow_rotations else (0,)):
            shape = footprint(kind, (0, 0), rotation)
            own = shape.inputs[sink_indices[0]]
            position = access[0] - own[0], access[1] - own[1]
            if state.can_place(node, position, rotation):
                result.append(DrivenCandidate(
                    position, rotation, "skeleton_access",
                    (source,), (access,),
                ))
    return list(dict.fromkeys(result))


def _group_output_ports(graph, positions, pitch):
    result = dict(positions)
    outputs = [node["id"] for node in graph.nodes if node["kind"] == "cc_output"]
    if not outputs:
        return result
    internal = [node["id"] for node in graph.nodes if node["kind"] != "cc_output"]
    points = []
    for node in internal:
        shape = footprint(graph.nodes[node]["kind"], result[node])
        points.extend((*shape.body, *shape.inputs, *shape.outputs))
    if not points:
        return result
    right = max(x for x, _ in points) + 8
    ordered = port_order(graph.nodes, "cc_output")
    ys = [result[node][1] for node in ordered]
    center = round(sum(ys) / len(ys))
    spacing = max(8, pitch)
    offset = center - ((len(ordered) - 1) * spacing) // 2
    for index, node in enumerate(ordered):
        result[node] = right, offset + index * spacing
    return result


def _ensure_port_access(graph, positions, planned, events):
    """Shift only a boundary row/column when its verified access gap is tight."""
    result = dict(positions)
    internal = [
        node["id"] for node in graph.nodes
        if node["kind"] not in {"cc_input", "cc_output"}
    ]
    if not internal:
        return result
    points = []
    for node in internal:
        shape = footprint(graph.nodes[node]["kind"], result[node])
        points.extend((*shape.body, *shape.inputs, *shape.outputs))
    core_min = min(x for x, _ in points)
    core_max = max(x for x, _ in points)
    changed = {}
    for kind in ("cc_input", "cc_output"):
        ports = [node["id"] for node in graph.nodes if node["kind"] == kind]
        if not ports:
            continue
        port_shape = footprint(kind, (0, 0), 0)
        port_points = (*port_shape.body, *port_shape.inputs, *port_shape.outputs)
        old_x = result[ports[0]][0]
        new_x = (
            core_min - 2 - max(x for x, _ in port_points)
            if kind == "cc_input"
            else core_max + 2 - min(x for x, _ in port_points)
        )
        if (kind == "cc_input" and new_x < old_x) or (
            kind == "cc_output" and new_x > old_x
        ):
            for node in ports:
                result[node] = new_x, result[node][1]
                changed[node] = new_x - old_x
    for node, dx in changed.items():
        events.append({
            "action": "adjust_boundary",
            "component": node,
            "dx": dx,
        })
        for net_id, plan in tuple(planned.items()):
            if plan.taps and plan.taps[0][0] == node:
                planned[net_id] = plan.translate(dx, 0)
    return result


def _retarget_planned_taps(graph, positions, rotations, planned):
    result = {}
    for net_id, plan in planned.items():
        net = analyze_nets(graph)[net_id]
        taps = []
        for node, old in plan.taps:
            if node == net_id:
                shape = footprint(
                    graph.nodes[node]["kind"], positions[node],
                    rotations.get(node, 0),
                )
                taps.append((node, shape.output))
                continue
            indices = [pin.index for pin in net.sinks if pin.node == node]
            if not indices:
                taps.append((node, old))
                continue
            shape = footprint(
                graph.nodes[node]["kind"], positions[node],
                rotations.get(node, 0),
            )
            taps.append((node, shape.inputs[indices[0]]))
        attached = {node for node, _ in taps}
        for pin in net.sinks:
            if pin.node in attached:
                continue
            shape = footprint(
                graph.nodes[pin.node]["kind"], positions[pin.node],
                rotations.get(pin.node, 0),
            )
            taps.append((pin.node, shape.inputs[pin.index]))
        axes = [tap[1] if plan.vertical else tap[0] for _, tap in taps[1:]]
        end = max(axes, default=plan.end)
        result[net_id] = PlannedSkeleton(
            net_id, plan.group, plan.lane, plan.start,
            max(plan.end, end), tuple(taps), plan.vertical,
        )
    return result


def _repair_planned_geometry(graph, positions, rotations, planned, events):
    """Move a planned trunk to the nearest collision-free access lane."""
    from .tc_geometry import check_geometry
    from .tc_route import build_tc_comps

    components = build_tc_comps(graph, positions, rotations=rotations)
    result = {}
    for net_id, plan in planned.items():
        taps = plan.taps
        if len(taps) < 2:
            result[net_id] = plan
            continue
        if plan.vertical:
            relevant = [point[0] for _, point in taps]
            start = min(point[1] for _, point in taps) - 4
            end = max(point[1] for _, point in taps) + 4
            lower, upper = min(relevant) - 12, max(relevant) + 12
            candidates = sorted(range(lower, upper + 1), key=lambda x: (abs(x-plan.lane), x))
            new_plan = lambda lane: PlannedSkeleton(
                net_id, plan.group, lane, start, end, taps, True,
            )
        else:
            relevant = [point[1] for _, point in taps]
            start = min(point[0] for _, point in taps) - 1
            end = max(point[0] for _, point in taps) + 4
            lower, upper = min(relevant) - 12, max(relevant) + 12
            candidates = sorted(range(lower, upper + 1), key=lambda y: (abs(y-plan.lane), y))
            new_plan = lambda lane: PlannedSkeleton(
                net_id, plan.group, lane, start, end, taps, False,
            )
        chosen = plan
        for lane in candidates:
            trial = new_plan(lane)
            wires = _planned_skeleton_wires(
                graph, positions, {net_id: trial},
            )
            try:
                check_geometry(components, wires)
            except AssertionError:
                continue
            chosen = trial
            break
        if chosen.lane != plan.lane:
            events.append({
                "action": "reroute_skeleton",
                "net": net_id,
                "old_lane": plan.lane,
                "new_lane": chosen.lane,
            })
        result[net_id] = chosen
    return result


def _connectivity_layout(
    graph, topology, config, *, pitch, budget, displacement=(0, 0), recognition=None,
):
    neighbors = region_neighbors(recognition) if recognition else {}
    positions, events = _source_positions(graph, topology, pitch)
    rotations = {}
    decisions = []
    planned, skeleton_events = _create_planned_skeletons(
        graph, positions, topology, pitch,
    )
    if displacement != (0, 0):
        dx, dy = displacement
        planned = {
            net_id: PlannedSkeleton(
                plan.net_id,
                plan.group,
                plan.lane + (dx if plan.vertical else dy),
                plan.start,
                plan.end,
                plan.taps,
                plan.vertical,
            )
            for net_id, plan in planned.items()
        }
        skeleton_events.append({
            "action": "move",
            "dx": dx,
            "dy": dy,
            "skeletons": sorted(planned),
        })
    skeleton_wires = _planned_skeleton_wires(graph, positions, planned)
    events.extend(skeleton_events)
    events.append({
        "action": "skeleton_planning_complete",
        "skeletons": sorted(planned),
        "placed_consumers": 0,
    })
    state = PlacementState(
        graph, config, nets=analyze_nets(graph), positions=positions,
        rotations=rotations, wires=skeleton_wires,
    )
    counts = defaultdict(int)
    remaining = set(range(len(graph.nodes))) - set(positions)
    expansions = 0
    while remaining:
        checkpoint()
        def frontier_key(node):
            sources = [source for source in graph.nodes[node]["inputs"] if source in planned]
            placed_inputs = sum(source in state.positions for source in graph.nodes[node]["inputs"])
            sink = state.nets.get(node)
            consumers = sum(pin.node in state.positions for pin in sink.sinks) if sink else 0
            return (-len(sources), -(placed_inputs + consumers), node)

        connected = [
            node for node in remaining
            if any(source in state.positions for source in graph.nodes[node]["inputs"])
            or (state.nets.get(node) and any(
                pin.node in state.positions for pin in state.nets[node].sinks
            ))
        ]
        node = min(connected or remaining, key=frontier_key)
        driven = _driven_candidates(
            state, graph, node, planned, counts, pitch, topology,
        )
        raw_pins = [
            DrivenCandidate(
                candidate.position, candidate.rotation,
                "pin_growth" if candidate.strategy.startswith("pin_") else candidate.strategy,
            )
            for candidate in generate_pin_candidates(state, node)
        ]
        if driven:
            # Once organizing geometry exists, its legal access candidates are
            # the primary placement space. Pin-only candidates are reserved
            # for components outside the selected signal system.
            candidates = driven
        else:
            wire_cells = state._wire_cells
            candidates = [
                candidate for candidate in raw_pins
                if not (
                    set(footprint(
                        graph.nodes[node]["kind"],
                        candidate.position,
                        candidate.rotation,
                    ).body) & wire_cells
                )
            ]
        best = None
        current_area = _layout_area(graph, state.positions)
        for candidate in candidates:
            if expansions >= budget:
                break
            expansions += 1
            trial = state.begin_transaction()
            if not trial.place(node, candidate.position, candidate.rotation):
                continue
            routed = (
                _attach_through_skeletons(
                    trial.state, graph, node, candidate, planned,
                )
                if candidate.nets else trial.route_incident(node)
            )
            if not routed and not candidate.nets:
                continue
            length = sum(_path_cost(wire["points"])[0] for wire in trial.state.wires)
            bends = sum(_path_cost(wire["points"])[1] for wire in trial.state.wires)
            area_delta = (
                _layout_area(graph, {**state.positions, node: candidate.position})
                - current_area
            )
            shape = footprint(graph.nodes[node]["kind"], candidate.position, candidate.rotation)
            reverse = 0
            for pin_index, source in enumerate(graph.nodes[node]["inputs"]):
                if source not in state.positions:
                    continue
                source_shape = footprint(
                    graph.nodes[source]["kind"], state.positions[source],
                    state.rotations.get(source, 0),
                )
                if source_shape.output is not None and source_shape.output[0] > shape.inputs[pin_index][0]:
                    reverse += 1
            score = placement_candidate_cost(
                routed=routed, shift=0, wire_length=length,
                wire_bends=bends, area_delta=area_delta,
                alignment=len(candidate.nets),
            )
            score += reverse * 120
            if candidate.strategy.startswith("skeleton"):
                score -= 200 + 100 * len(candidate.nets)
            else:
                score += 50
            strategy_rank = (
                0 if candidate.strategy == "multi_skeleton_access"
                else 1 if candidate.strategy == "skeleton_access"
                else 2
            )
            key = (
                strategy_rank, score, local_distance(node, candidate.position, state.positions, neighbors),
                candidate.strategy,
                candidate.rotation, candidate.position,
            )
            if best is None or key < best[0]:
                best = key, candidate, trial, routed
        if best is None:
            if not config.hierarchy.local_fallback:
                raise RuntimeError(f"No routed local placement for node {node}")
            recovery = next(
                (candidate for candidate in raw_pins
                 if (lambda trial: (
                     trial.place(node, candidate.position, candidate.rotation)
                 ))(state.begin_transaction())),
                None,
            )
            if recovery is not None and state.commit_place(
                node, recovery.position, recovery.rotation,
            ):
                position, rotation = recovery.position, recovery.rotation
            else:
                shape = footprint(graph.nodes[node]["kind"], (0, 0), 0)
                points = [point for point in state.positions.values()]
                xs = [point[0] for point in points] or [0]
                ys = [point[1] for point in points] or [0]
                position = None
                for y in range(min(ys)-8, max(ys)+17, 4):
                    for x in range(min(xs)-8, max(xs)+17, 4):
                        candidate = (
                            x - min(p[0] for p in (*shape.body, *shape.inputs)),
                            y - min(p[1] for p in (*shape.body, *shape.inputs)),
                        )
                        if state.commit_place(node, candidate, 0):
                            position, rotation = candidate, 0
                            break
                    if position is not None:
                        break
                if position is None:
                    raise RuntimeError(f"Topology could not place recovered component {node}")
            rotations[node] = rotation
            decisions.append({
                "component": node, "strategy": "pin_growth_recovery",
                "position": list(position), "rotation": rotation, "nets": [],
                "trial_routed": False,
            })
            events.append({
                "action": "place_component", "component": node,
                "strategy": "pin_growth_recovery",
            })
        else:
            _, chosen, trial, routed = best
            state.load(trial.state)
            rotations[node] = chosen.rotation
            positions = state.positions
            strategy = chosen.strategy
            decisions.append({
                "component": node,
                "strategy": strategy,
                "position": list(chosen.position),
                "rotation": chosen.rotation,
                "nets": list(chosen.nets),
                "trial_routed": routed,
            })
            if chosen.nets:
                events.append({
                    "action": "place_consumer",
                    "component": node,
                    "strategy": strategy,
                    "nets": list(chosen.nets),
                })
                shape = footprint(
                    graph.nodes[node]["kind"], chosen.position, chosen.rotation,
                )
                for source in chosen.nets:
                    indices = [
                        pin.index for pin in topology.profiles[source].net.sinks
                        if pin.node == node
                    ]
                    if not indices:
                        continue
                    point = shape.inputs[indices[0]]
                    old = planned[source]
                    attached = old.attach(node, point)
                    planned[source] = attached
                    if attached.end > old.end:
                        events.append({
                            "action": "extend",
                            "net": source,
                            "component": node,
                            "old_end": old.end,
                            "new_end": attached.end,
                        })
                    counts[source] += 1
            else:
                events.append({
                    "action": "place_component",
                    "component": node,
                    "strategy": strategy,
                })
        remaining.remove(node)
    positions = _group_output_ports(graph, state.positions, pitch)
    positions = _ensure_port_access(graph, positions, planned, events)
    for node in positions:
        if graph.nodes[node]["kind"] in {"cc_input", "cc_output"}:
            rotations[node] = 0
    planned = _retarget_planned_taps(graph, positions, rotations, planned)
    planned = _repair_planned_geometry(
        graph, positions, rotations, planned, events,
    )
    seed_wires = _planned_skeleton_wires(graph, positions, planned)
    return positions, rotations, decisions, events, planned, seed_wires, expansions


@timed("refinement")
def _refine_pin_driven(
    graph, positions, rotations, topology, skeletons, config, budget, recognition,
):
    """Move flexible components to real-pin or real-network access candidates."""
    neighbors = region_neighbors(recognition)
    partners = {}
    for item in recognition.structures:
        if item.kind == "attach" and item.hints.get("output_adapter"):
            adapter, producer = item.nodes
            partners[adapter] = producer
            partners[producer] = adapter
    locked = _locked_nodes(recognition) | {
        node["id"] for node in graph.nodes
        if node["kind"] in {"cc_input", "cc_output", "decoder_pin"}
    }
    decisions = []
    expansions = 0
    current_area = _layout_area(graph, positions)
    flexible = [
        node["id"] for node in graph.nodes
        if node["id"] not in locked
    ]
    flexible.sort(key=lambda node: (
        -len(graph.nodes[node]["inputs"]),
        graph.nodes[node]["kind"],
        node,
    ))
    for node in flexible:
        checkpoint()
        if expansions >= budget:
            break
        initial = positions[node]
        rest = {other: point for other, point in positions.items() if other != node}
        state = PlacementState(
            graph, config, nets=analyze_nets(graph), positions=rest,
            rotations={key: value for key, value in rotations.items() if key != node},
        )
        # Keep escape tracks available where possible. A committed route
        # can still justify a different access direction.
        escapes = set()
        for other, point in rest.items():
            kind = graph.nodes[other]["kind"]
            angle = rotations.get(other, 0)
            escapes.update(pin_escape(kind, footprint(kind, point, angle), angle))
        candidates = generate_pin_candidates(state, node)
        candidates.extend(_skeleton_candidates(state, graph, node, skeletons))
        candidates = list(dict.fromkeys(candidates))
        seed = PinCandidate(initial, rotations.get(node, 0), "structure_seed")
        if not any(candidate.position == initial and candidate.rotation == seed.rotation
                   for candidate in candidates):
            candidates.append(seed)
        if node in partners:
            # Include the grouped seed even when raw pin growth fills the
            # search budget. Rank nearby alternatives before truncating.
            px, py = rest[partners[node]]
            candidates.sort(key=lambda c: abs(c.position[0]-px) + abs(c.position[1]-py))
        best = None
        for candidate in candidates[:config.placement.candidate_limit]:
            checkpoint()
            if expansions >= budget:
                break
            expansions += 1
            transaction = state.begin_transaction()
            if not transaction.place(node, candidate.position, candidate.rotation):
                continue
            candidate_positions = {**positions, node: candidate.position}
            if mandatory_failures(check_invariants(graph, recognition, candidate_positions)):
                continue
            routed = transaction.route_incident(node)
            if transaction.hard_failure:
                continue
            length = bends = 0
            if routed:
                length = sum(_path_cost(wire["points"])[0]
                             for wire in transaction.state.wires)
                bends = sum(_path_cost(wire["points"])[1]
                            for wire in transaction.state.wires)
            shift = abs(candidate.position[0] - initial[0]) + abs(candidate.position[1] - initial[1])
            alignment = _shared_alignment_bonus(
                graph, topology, node, candidate.position,
            )
            area_delta = _layout_area(graph, candidate_positions) - current_area
            score = placement_candidate_cost(
                routed=routed, shift=shift, wire_length=length,
                wire_bends=bends, area_delta=area_delta,
                alignment=alignment,
            )
            kind = graph.nodes[node]["kind"]
            shape = footprint(kind, candidate.position, candidate.rotation)
            cells = shape.body | set(shape.inputs) | set(shape.outputs)
            blocked = (cells & escapes) | (pin_escape(kind, shape, candidate.rotation)
                                           & (state._body_cells | state._pin_cells))
            if node in partners:
                distance = abs(candidate.position[0]-px) + abs(candidate.position[1]-py)
                score += 16 * distance
            key = (len(blocked), score, local_distance(node, candidate.position, positions, neighbors),
                   candidate.strategy, candidate.rotation, candidate.position)
            if best is None or key < best[0]:
                best = key, candidate, routed
        if best is None:
            decisions.append({
                "component": node, "strategy": "structure_seed",
                "position": list(initial), "rated": False,
            })
            continue
        _, chosen, routed = best
        positions[node] = chosen.position
        rotations[node] = chosen.rotation
        current_area = _layout_area(graph, positions)
        strategy = (
            "pin_aligned" if chosen.strategy.startswith("pin_")
            else chosen.strategy
        )
        decisions.append({
            "component": node,
            "strategy": strategy,
            "position": list(chosen.position),
            "rotation": chosen.rotation,
            "trial_routed": routed,
            "expansions": len(candidates),
            "region_neighbors": sorted(neighbors.get(node, ())),
        })
    return positions, rotations, decisions, expansions


def _route_metrics(graph, positions, rotations, wires):
    from .tc_route import build_tc_comps
    from .tc_geometry import check_geometry

    components = build_tc_comps(graph, positions, rotations=rotations)
    geometry = check_geometry(components, wires)
    width, height = geometry.bounds
    direct = sum(
        len(wire["points"]) == 2
        and (wire["points"][1][0] == wire["points"][0][0]
             or wire["points"][1][1] == wire["points"][0][1])
        for wire in wires
    )
    return {
        "width": width,
        "height": height,
        "area": (width + 1) * (height + 1),
        "wire_length": geometry.length,
        "wire_bends": geometry.bends,
        "wire_crossings": geometry.crossings,
        "direct_pin_connections": direct,
        "component_collisions": 0,
    }


def _select_pattern_candidate(
    graph, recognition, patterns, config, *, eligible_kinds=None,
):
    ownership = resolve_pattern_ownership(patterns, graph=graph)
    candidates = generate_pattern_candidates(graph, patterns, ownership, config)
    if eligible_kinds is not None:
        candidates = tuple(
            candidate for candidate in candidates
            if candidate.pattern_kind in eligible_kinds
        )
    reports = []
    selected = None
    for candidate in candidates:
        record = {**candidate.to_dict(), "accepted": False}
        reports.append(record)
        failures = mandatory_failures(check_invariants(
            graph, recognition, candidate.positions,
        ))
        if failures:
            record["reason"] = "mandatory invariant: " + ", ".join(
                item.name for item in failures
            )
            continue
        try:
            wires, _ = _route_positions(
                graph, candidate.positions, candidate.rotations, config,
            )
            wires = _label_wires(
                graph, candidate.positions, candidate.rotations, wires,
            )
            from .tc_route import build_tc_comps
            from .tc_layout_invariants import check_port_boundaries
            from .tc_validation import layout_components, validate_layout

            components = build_tc_comps(
                graph, candidate.positions, rotations=candidate.rotations,
            )
            validate_layout(
                graph,
                {
                    "components": components,
                    "wires": wires,
                },
            )
            geometry = validate_layout(
                graph, {"components": components, "wires": wires}
            )
            check_port_boundaries(
                layout_components(graph, components),
                geometry.footprints,
                gaps=(2, 2),
            )
        except (AssertionError, RuntimeError, ValueError, KeyError) as error:
            record["reason"] = str(error)
            continue
        metrics = _route_metrics(
            graph, candidate.positions, candidate.rotations, wires,
        )
        record.update(metrics=metrics, accepted=True)
        score = (
            metrics["wire_crossings"],
            metrics["area"],
            metrics["wire_length"],
            metrics["wire_bends"],
            candidate.name,
        )
        if selected is None or score < selected[0]:
            selected = score, candidate, wires, record
    trace = {
        "patterns": [pattern.to_dict() for pattern in patterns],
        "ownership": {str(node): owner for node, owner in sorted(ownership.items())},
        "candidates": reports,
        "selected": selected[1].name if selected is not None else None,
        "selected_pattern_id": selected[1].pattern_id if selected is not None else None,
        "selected_pattern_kind": selected[1].pattern_kind if selected is not None else None,
    }
    return selected, trace


def _chain_variant(recognition, pattern, axes):
    """Only the proposed template promises these directions, never the DAG."""
    structures = [
        replace(item, hints={**item.hints, "local_axes": axes})
        if item.kind == "chain" and item.nodes == pattern.nodes else item
        for item in recognition.structures
    ]
    return replace(recognition, structures=structures)


@timed("refinement")
def _apply_local_pattern_candidates(
    graph, recognition, patterns, positions, rotations, config, routing_seeds,
):
    candidates = generate_local_pattern_candidates(graph, patterns, positions)
    # A complete chain can also be re-grown in a different local frame.
    # Keep pin growth as a competing baseline, including its rotations.
    chains = {p.id: p for p in patterns if p.kind == "chain"}
    variants = generate_pattern_candidates(graph, chains.values(), {}, config)
    candidates = (*candidates, *variants)
    records = []
    best = None
    for candidate in (None, *candidates):
        checkpoint()
        positions_to_try = positions if candidate is None else candidate.positions
        trial_rotations = (candidate.rotations if candidate and candidate.pattern_kind == "chain"
                           else rotations)
        scope = recognition
        if candidate and candidate.pattern_kind == "chain":
            scope = _chain_variant(recognition, chains[candidate.pattern_id], candidate.metadata["local_axes"])
        failures = mandatory_failures(check_invariants(graph, scope, positions_to_try))
        if failures:
            if candidate is not None:
                records.append({**candidate.to_dict(), "accepted": False,
                                "reason": "mandatory invariant: " + ", ".join(f.name for f in failures)})
            continue
        try:
            wires, _ = _route_positions(
                graph, positions_to_try, trial_rotations, config,
                seed_wires=routing_seeds if candidate is None else (),
            )
            wires = _label_wires(graph, positions_to_try, trial_rotations, wires)
            from .tc_route import build_tc_comps
            from .tc_validation import validate_layout

            components = build_tc_comps(
                graph, positions_to_try, rotations=trial_rotations,
            )
            geometry = validate_layout(graph, {"components": components, "wires": wires})
            from .tc_layout_invariants import check_port_boundaries
            check_port_boundaries(components, geometry.footprints)
        except (AssertionError, RuntimeError, ValueError, KeyError) as error:
            if candidate is not None:
                records.append({**candidate.to_dict(), "accepted": False, "reason": str(error)})
            continue
        metrics = _route_metrics(graph, positions_to_try, trial_rotations, wires)
        record = (
            {"name": "existing_local_placement", "accepted": True, "metrics": metrics}
            if candidate is None else
            {**candidate.to_dict(), "accepted": True, "metrics": metrics}
        )
        records.append(record)
        score = (
            metrics["wire_crossings"],
            component_area(graph, positions_to_try, trial_rotations) if variants else metrics["area"],
            metrics["wire_length"],
            metrics["wire_bends"],
            record["name"],
        )
        if best is None or score < best[0]:
            best = score, candidate, positions_to_try, wires, record
    if best is None:
        return positions, routing_seeds, {
            "candidates": records,
            "selected": None,
        }
    _, candidate, chosen_positions, chosen_wires, record = best
    if candidate and candidate.pattern_kind == "chain":
        rotations.update(candidate.rotations)
    return chosen_positions, chosen_wires, {
        "candidates": records,
        "selected": record["name"],
        "selected_pattern": None if candidate is None else candidate.pattern_id,
        "local_axes": record.get("local_axes"),
    }


def _affinity_quality_acceptable(baseline, candidate):
    return (
        candidate["area"] <= 1.05 * baseline["area"]
        and candidate["wire_length"] <= 1.05 * baseline["wire_length"]
        and candidate["wire_bends"] <= max(baseline["wire_bends"] + 2,
                                           1.05 * baseline["wire_bends"])
        and candidate["wire_crossings"] <= baseline["wire_crossings"]
    )


def _try_affinity_candidate(graph, recognition, config, affinity, geometry, baseline):
    from .tc_layout_invariants import check_port_boundaries
    from .tc_route import build_tc_comps
    from .tc_validation import validate_layout

    positions, rotations = geometry.positions, geometry.rotations
    record = {
        "changes": geometry.changes,
        "groups": describe_groups(graph, affinity, positions, rotations, geometry.changes),
        "initial_candidate_area": component_area(graph, positions, rotations),
        "accepted": False,
    }
    try:
        if mandatory_failures(check_invariants(graph, recognition, positions)):
            raise ValueError("mandatory structure invariant")
        if affinity.level >= AffinityLevel.E:
            errors = escape_conflicts(graph, affinity, positions, rotations)
            if errors:
                raise ValueError(f"Joint pin escape failed: {errors[0]}")
        wires, trace = _route_positions(graph, positions, rotations, config)
        wires = _label_wires(graph, positions, rotations, wires)
        components = build_tc_comps(graph, positions, rotations=rotations)
        board = validate_layout(graph, {"components": components, "wires": wires})
        check_port_boundaries(components, board.footprints, gaps=(2, 2))
        metrics = _route_metrics(graph, positions, rotations, wires)
        record["metrics"] = metrics
        record["baseline_metrics"] = baseline
        if not _affinity_quality_acceptable(baseline, metrics):
            raise ValueError("Stage 2 quality protection")
    except (AssertionError, RuntimeError, ValueError, KeyError) as error:
        record["reason"] = str(error)
        return None, record
    record["accepted"] = True
    return (positions, rotations, wires, trace), record


@budget_entry
@timed("placement")
def layout_topology(
    graph, config: LayoutConfig | None = None, *, max_expansions: int | None = None,
    skeleton_pitch: int | None = None, skeleton_displacement: tuple[int, int] = (0, 0),
    _affinity_level: AffinityLevel = AffinityLevel.E, recognition=None, allow_global_relayout=True,
) -> TopologyLayoutResult:
    """Create the experimental adaptive topology layout."""
    config = config or LayoutConfig()
    if max_expansions is None:
        max_expansions = config.optimization.topology_expansion_budget
    if skeleton_pitch is None:
        skeleton_pitch = config.topology.skeleton_pitch
    if max_expansions < 1:
        raise RuntimeError("Topology layout exhausted its local placement budget")
    if skeleton_pitch < 8:
        raise ValueError("skeleton_pitch must be at least 8")

    recognition = recognition or recognize(graph)
    nets = recognition.nets
    topology_options = config.topology
    if config.signal_organization != "adaptive":
        topology_options = replace(
            topology_options,
            skeleton_strategy=config.signal_organization,
        )
    topology = analyze_network_topology(
        graph, nets, recognition, options=topology_options,
    )
    selected = set()

    def collect(item):
        selected.add(item.id)
        for child in item.children:
            collect(child)

    collect(recognition.root)
    regular = any(
        item.id in selected and item.kind in {
            "carry_chain", "register_bank", "mux_tree", "repeat",
        }
        for item in recognition.structures
    )
    sequential = any(
        node["kind"] in {"register_word", "register_bit", "counter"}
        for node in graph.nodes
    )
    has_decoder = any(node["kind"] == "decoder_pin" for node in graph.nodes)
    flat_limit = config.topology.flat_leaf_component_limit
    from .tc_pin_map import pin_plan
    interface = pin_plan(graph)
    connectivity_driven = (
        not interface and len(graph.nodes) <= flat_limit
        and not regular and not sequential and not has_decoder
    )
    route_trace = {}
    floorplan = None
    spacing = None
    planned = {}
    events = []
    routing_seeds = []
    spacing_events = []
    geometry_variable_trace = []
    patterns = extract_topology_patterns(graph, recognition, topology)
    rigid_geometry_scopes = extract_rigid_geometry_scopes(recognition)
    affinity = None
    if _affinity_level != AffinityLevel.A:
        rigid_nodes = _locked_nodes(recognition)
        rigid_nodes.update(
            node for item in recognition.structures
            if item.id in selected and item.kind == "mux_tree" for node in item.nodes
        )
        affinity = organize_affinity_groups(
            build_affinity_plan(graph, recognition, _affinity_level, rigid_nodes), patterns,
        )
    pattern_selected = None
    pattern_trace = {
        "patterns": [pattern.to_dict() for pattern in patterns],
        "ownership": {},
        "candidates": [],
        "selected": None,
        "selected_pattern_id": None,
        "selected_pattern_kind": None,
    }
    if not interface and len(graph.nodes) <= flat_limit:
        pattern_selected, pattern_trace = _select_pattern_candidate(
            graph, recognition, patterns, config,
            eligible_kinds={"fork", "join", "fork_join", "spine", "bundle"},
        )
    if pattern_selected is not None:
        _, chosen, routing_seeds, pattern_record = pattern_selected
        positions = dict(chosen.positions)
        rotations = dict(chosen.rotations)
        decisions = [
            {
                "component": node,
                "strategy": f"pattern:{chosen.name}",
                "pattern": chosen.pattern_id,
                "position": list(position),
            }
            for node, position in sorted(positions.items())
        ]
        events = [
            {
                "action": "pattern_candidate_selected",
                "candidate": chosen.name,
                "pattern": chosen.pattern_id,
            },
            {
                "action": "place_component",
                "strategy": "pattern_generated",
            },
        ]
        used_floorplan = False
        expansions = len(pattern_trace["candidates"])
        spacing = SpacingPlan(config.geometry)
        spacing.seed_floorplan(
            graph,
            SimpleNamespace(slots=positions, region_of={}),
            topology,
            geometry_scopes=rigid_geometry_scopes,
        )
    elif connectivity_driven:
        positions, rotations, decisions, events, planned, routing_seeds, expansions = _connectivity_layout(
            graph, topology, config, pitch=skeleton_pitch,
            budget=max_expansions, displacement=skeleton_displacement, recognition=recognition,
        )
        used_floorplan = False
        spacing = SpacingPlan(config.geometry)
        spacing.seed_floorplan(
            graph, _spacing_floorplan(graph), topology,
            geometry_scopes=rigid_geometry_scopes,
        )
        chain_patterns = [pattern for pattern in patterns if pattern.kind == "chain"]
        if chain_patterns:
            chosen_chain = chain_patterns[0]
            pattern_trace["selected"] = "chain-pin-growth"
            pattern_trace["selected_pattern_id"] = chosen_chain.id
            pattern_trace["selected_pattern_kind"] = "chain"
            pattern_trace["candidates"].append({
                "name": "chain-pin-growth",
                "pattern": chosen_chain.id,
                "pattern_kind": "chain",
                "strategy": "pin_aligned_chain",
                "accepted": True,
                "source": "existing_real_pin_growth",
            })
    else:
        floorplan = plan(
            graph, recognition, config,
            orientation="wide" if len(graph.nodes) <= 320 else "tall",
            compact=True,
        )
        spacing = SpacingPlan(config.geometry)
        spacing.seed_floorplan(
            graph, floorplan, topology,
            geometry_scopes=rigid_geometry_scopes,
        )
        positions = {}
        rotations = {}
        decisions = []
        expansions = 0
        if len(graph.nodes) <= flat_limit:
            attempts = config.optimization.local_refinement_iterations + 1
            for _ in range(attempts):
                positions = materialize_floorplan(
                    graph, floorplan, topology, min_gap=1,
                    spacing=spacing if config.geometry.adaptive_space else None,
                )
                positions = _copy_rigid_shapes(graph, positions, recognition)
                positions, applied = apply_structure_aware_geometry(
                    positions, rigid_geometry_scopes,
                )
                if applied:
                    geometry_variable_trace = applied
                _require_geometry(graph, recognition, positions)
                try:
                    initial_wires, route_trace = _route_positions(
                        graph, positions, rotations, config, pad=6,
                    )
                    break
                except TopologyRouteFailure as error:
                    changed = spacing.expand_for_failed_nets(
                        error.failed_nets, floorplan, graph,
                    )
                    spacing_events.append({
                        "failed_nets": list(error.failed_nets),
                        "expanded": [list(item) for item in changed],
                    })
                    if not changed:
                        raise
            else:
                raise TopologyRouteFailure(())
            initial_wires = _label_wires(graph, positions, rotations, initial_wires)
            skeletons = build_skeletons(initial_wires, nets, topology)
            if rigid_geometry_scopes:
                decisions = [{
                    "component": node,
                    "strategy": "rigid_pattern_geometry",
                    "position": list(position),
                } for node, position in sorted(positions.items())]
            else:
                try:
                    positions, rotations, decisions, expansions = _refine_pin_driven(
                        graph, positions.copy(), rotations.copy(), topology, skeletons,
                        config, max_expansions, recognition,
                    )
                except PhaseTimeout:
                    # Keep the already routed floorplan, without partial pin moves.
                    pass
            positions = _place_ports(graph, positions)
        else:
            positions = materialize_floorplan(
                graph, floorplan, topology, min_gap=1,
                spacing=spacing if config.geometry.adaptive_space else None,
            )
            positions = _copy_rigid_shapes(graph, positions, recognition)
            positions, geometry_variable_trace = apply_structure_aware_geometry(
                positions, rigid_geometry_scopes,
            )
        _require_geometry(graph, recognition, positions)
        used_floorplan = True
        events = [
            {"action": "floorplan_materialized", "components": len(positions)},
            {"action": "place_component", "strategy": "structure_materialized"},
        ]
    checkpoint()
    local_pattern_trace = {
        "candidates": [],
        "selected": None,
        "selected_pattern": None,
    }
    initial_proposal = None
    if affinity and affinity.groups and len(graph.nodes) <= flat_limit:
        initial_proposal = propose_affinity_geometry(
            graph, affinity, positions, rotations, recognition=recognition,
            allow_rotations=config.placement.allow_rotations,
        )
    if not interface and pattern_selected is None and len(graph.nodes) <= flat_limit:
        trial_rotations = rotations.copy()
        try:
            positions, routing_seeds, local_pattern_trace = _apply_local_pattern_candidates(
                graph, recognition, patterns, positions, trial_rotations,
                config, routing_seeds,
            )
            rotations = trial_rotations
        except PhaseTimeout as error:
            local_pattern_trace["stopped"] = str(error)

    if local_pattern_trace.get("local_axes"):
        chosen = next(p for p in patterns if p.id == local_pattern_trace["selected_pattern"])
        recognition = _chain_variant(recognition, chosen, local_pattern_trace["local_axes"])
    affinity_candidate = None
    affinity_record = None
    affinity_baseline = None
    affinity_commit = None
    initial_area = component_area(graph, positions, rotations)
    # Both branches below already have a successfully validated Stage 2 route.
    # Spend its existing final trial on a distinct initial geometry, retaining
    # the Stage 2 snapshot as the rollback target.
    if initial_proposal and initial_proposal.changes and (
        pattern_selected is not None or local_pattern_trace["selected"] is not None
    ):
        if initial_proposal.positions != positions or initial_proposal.rotations != rotations:
            affinity_candidate = initial_proposal
            affinity_baseline = _route_metrics(graph, positions, rotations, routing_seeds)
    route_mode = "maze"
    route_error = None
    seed_attempts = [routing_seeds]
    if routing_seeds:
        seed_attempts.append(())
    if affinity_candidate is not None:
        affinity_commit, affinity_record = _try_affinity_candidate(
            graph, recognition, config, affinity, affinity_candidate, affinity_baseline,
        )
        if affinity_commit is not None:
            positions, rotations, wires, final_route_trace = affinity_commit
            initial_area = affinity_record["initial_candidate_area"]
            planned = _retarget_planned_taps(graph, positions, rotations, planned)
            if spacing is not None:
                accepted_groups = {change["group"] for change in affinity_candidate.changes}
                spacing.bind_attachment_owners(
                    group for group in affinity.groups if group.id in accepted_groups
                )
            route_mode = "affinity_trial"
        else:
            wires = routing_seeds
            final_route_trace = {
                "route_failed_nets": 0, "route_refinement": True,
                "routing_seed_segments": len(wires),
            }
    else:
        for seeds in seed_attempts:
            try:
                try:
                    wires, final_route_trace = _route_positions(
                        graph, positions, rotations, config, pad=6,
                        seed_wires=seeds,
                    )
                except TopologyRouteFailure as failure:
                    if not (used_floorplan and len(graph.nodes) > flat_limit
                            and config.geometry.adaptive_space and not seeds):
                        raise
                    positions, wires, spacing = _repair_large_spacing(
                        graph, floorplan, rotations, config, spacing, topology,
                        recognition, failure, spacing_events,
                    )
                    final_route_trace = {"route_failed_nets": 0, "routing_seed_segments": 0,
                                         "local_spacing_repair": True}
                wires = _label_wires(graph, positions, rotations, wires)
                from .tc_route import build_tc_comps
                from .tc_validation import validate_layout

                validate_layout(
                    graph,
                    {
                        "components": build_tc_comps(
                            graph, positions, rotations=rotations,
                        ),
                        "wires": wires,
                    },
                )
                route_mode = "maze" if seeds else "maze_unseeded"
                break
            except (AssertionError, RuntimeError, KeyError) as error:
                route_error = error
        else:
            if not allow_global_relayout or not config.hierarchy.local_fallback:
                raise route_error or RuntimeError("Topology route failed without local fallback")
            from .tc_channels import route_channels

            by_x = defaultdict(list)
            for node, (x, y) in positions.items():
                by_x[x].append((y, node))
            columns = [[node for _, node in sorted(by_x[x])] for x in sorted(by_x)]
            from .tc_region_physical import grid_capacity
            max_columns, max_rows = grid_capacity(config)
            folded = None
            width = None
            if len(columns) > max_columns or max(map(len, columns)) > max_rows:
                from .tc_strategy import structured_columns
                from .tc_regions import regional_plan

                width = max(1, min(max_columns-2, round(len(positions)**0.5)))
                folded = structured_columns(graph, recognition, config, width)
                proposal = regional_plan(graph, recognition, config, width, folded, guided=True)
                if proposal:
                    folded, route_trace["canvas_recovery"] = proposal
                columns = None
            channel_trace = {}
            positions, wires = route_channels(
                graph, cols_target=width,
                columns=columns, floorplan=folded, config=config, net_info=nets,
                trace=channel_trace,
            )
            rotations = {}
            final_route_trace = {
                "route_failed_nets": 0,
                "route_refinement": True,
                "routing_seed_segments": 0,
                "topology_channel_fallback": True,
            }
            route_trace["channels"] = channel_trace.get("channels", [])
            route_mode = "channels"
    route_trace.update(final_route_trace)
    if (route_mode != "channels" and not final_route_trace.get("local_spacing_repair")
            and affinity_commit is None and used_floorplan
            and spacing is not None and not rigid_geometry_scopes
            and config.geometry.adaptive_space
            and config.optimization.local_refinement_iterations):
        current_metrics = _route_metrics(graph, positions, rotations, wires)

        def accept_contraction(candidate_positions, candidate_wires, _trace):
            from .tc_route import build_tc_comps
            from .tc_validation import validate_layout

            candidate_metrics = _route_metrics(
                graph, candidate_positions, rotations, candidate_wires
            )
            if (candidate_metrics["area"] >= current_metrics["area"]
                    or candidate_metrics["wire_length"] > current_metrics["wire_length"]
                    or candidate_metrics["wire_crossings"] > current_metrics["wire_crossings"]):
                return False
            validate_layout(
                graph,
                {
                    "components": build_tc_comps(
                        graph, candidate_positions, rotations=rotations,
                    ),
                    "wires": candidate_wires,
                },
            )
            return True

        try:
            contracted_positions, contracted_wires, contracted_trace, contractions = (
                _contract_with_spacing(
                    graph, floorplan, rotations, config, spacing, topology,
                    accept=accept_contraction, recognition=recognition,
                )
            )
            positions = contracted_positions
            wires = _label_wires(graph, positions, rotations, contracted_wires)
            route_trace.update(contracted_trace)
            spacing_events.extend(contractions)
        except (TopologyRouteFailure, PhaseTimeout):
            pass
    skeletons = build_skeletons(wires, nets, topology)
    _require_geometry(graph, recognition, positions)
    if spacing is not None:
        spacing.observe_route(positions, wires, nets, topology)
    metrics = _route_metrics(graph, positions, rotations, wires)
    strategy_counts = {
        "pin_driven": 0, "skeleton_driven": 0,
        "repeated_structure": 0, "pattern_driven": 0,
    }
    for decision in decisions:
        strategy = decision["strategy"]
        if strategy.startswith("pattern:"):
            strategy_counts["pattern_driven"] += 1
        elif strategy.startswith("skeleton") or strategy == "multi_skeleton_access":
            strategy_counts["skeleton_driven"] += 1
        elif strategy in {"structure_seed", "structure_materialized", "repeated_structure"}:
            strategy_counts["repeated_structure"] += 1
        elif strategy not in {"boundary_source", "local_source"}:
            strategy_counts["pin_driven"] += 1
    if used_floorplan and regular:
        strategy_counts["repeated_structure"] = len(_locked_nodes(recognition))
    first_component = next(
        (index for index, event in enumerate(events)
         if event["action"].startswith("place")),
        -1,
    )
    last_floorplan = max(
        (index for index, event in enumerate(events)
         if event["action"] == "floorplan_materialized"),
        default=-1,
    )
    trace = {
        "strategy": (
            f"pattern-{pattern_trace['selected_pattern_kind']}"
            if pattern_trace.get("selected")
            else "adaptive-connectivity" if connectivity_driven
            else "adaptive-structural"
        ),
        "functional_roles": recognition.roles,
        "structure_checks": [vars(c) for c in check_invariants(graph, recognition, positions)],
        "independent_completion": route_mode != "channels",
        "used_semantic_fallback": False,
        "region_strategies": {
            "flexible_logic": (
                "pin_growth" if connectivity_driven
                else "pin_refinement" if len(graph.nodes) <= flat_limit
                else "structural_only"
            ),
            "shared_logic": (
                "skeleton_guided" if connectivity_driven and planned
                else "not_applicable"
            ),
            "regular_logic": (
                "structural_materialized" if used_floorplan else "not_applicable"
            ),
        },
        "expansions": expansions,
        "final_route_mode": route_mode,
        "seed_retry": route_mode == "maze_unseeded" and bool(routing_seeds),
        "used_semantic_floorplan": used_floorplan,
        "floorplan_columns": (
            len({x for x, _ in floorplan.slots.values()}) if floorplan is not None else None
        ),
        "skeleton_pitch": skeleton_pitch,
        "signal_organization": config.signal_organization,
        "skeleton_strategy": topology_options.skeleton_strategy,
        "skeleton_displacement": list(skeleton_displacement),
        "spacing": {
            "events": spacing_events,
            "decisions": [
                {
                    "axis": decision.axis,
                    "boundary": decision.boundary,
                    "minimum": decision.minimum,
                    "preferred": decision.preferred,
                    "actual": decision.actual,
                    "demand": decision.demand,
                    "reasons": list(decision.reasons),
                    "scope": decision.scope,
                    "scope_id": decision.scope_id,
                    "owners": list(decision.owners),
                }
                for decision in (spacing.snapshot() if spacing is not None else ())
            ],
        },
        "pattern_layout": pattern_trace,
        "local_pattern_layout": local_pattern_trace,
        "geometry_variables": geometry_variable_trace,
        "skeleton_events": events,
        "planned_skeletons": {
            str(net_id): skeleton.to_dict() for net_id, skeleton in sorted(planned.items())
        },
        "skeleton_driven_components": sum(1 for decision in decisions if decision.get("nets")),
        "skeletons_created_before_consumers": sum(
            1 for event in events if event["action"] == "create"
        ),
        "network_access_decisions": sum(
            1 for decision in decisions if decision["strategy"].startswith("skeleton")
            or decision["strategy"] == "multi_skeleton_access"
        ),
        "strategy_counts": strategy_counts,
        "first_component_placement_event": first_component,
        "last_floorplan_event": last_floorplan,
        "network_groups": {
            str(net_id): topology.profiles[net_id].shared_group
            for net_id in sorted(topology.profiles)
        },
        "topology": {
            "groups": [list(group) for group in topology.groups],
            "profiles": {
                str(net_id): profile.to_dict()
                for net_id, profile in sorted(topology.profiles.items())
            },
            "skeletons": sorted(topology.skeletons),
        },
        "skeletons": skeletons.to_dict(),
        "decisions": decisions,
        **route_trace,
    }
    final_area = component_area(graph, positions, rotations)
    compaction_gain = (initial_area - final_area) / initial_area if initial_area else None
    trace["initial_candidate_area"] = initial_area
    trace["post_compaction_gain"] = compaction_gain
    if affinity:
        changes = affinity_candidate.changes if affinity_candidate else []
        measurements = affinity_metrics(graph, affinity, positions, rotations, wires)
        trace["affinity"] = {
            "level": affinity.level.name,
            "hyperedges": affinity.hyperedges,
            "groups": describe_groups(graph, affinity, positions, rotations, changes),
            "ownership": affinity.ownership,
            "conflicts": affinity.conflicts,
            "candidates": [affinity_record] if affinity_record else [],
            "metrics": {
                **measurements,
                "affinity_driven_candidate_count": int(affinity_record is not None),
                "accepted_affinity_candidate_count": int(affinity_commit is not None),
                "initial_candidate_area": initial_area,
                "post_compaction_gain": compaction_gain,
            },
        }
    return TopologyLayoutResult(
        positions, rotations, wires, decisions, trace, metrics,
        trace["strategy"],
    )
