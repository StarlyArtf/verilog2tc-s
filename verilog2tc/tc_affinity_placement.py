"""Construct pin-aligned candidates and measure their physical connections."""

from collections import Counter, defaultdict, deque
from dataclasses import asdict, dataclass

from .tc_geometry import GeometryError, footprint, transform
from .tc_layout_invariants import check_invariants, mandatory_failures


@dataclass
class AffinityGeometry:
    positions: dict
    rotations: dict
    changes: list


def _distance(left, right):
    return abs(left[0] - right[0]) + abs(left[1] - right[1])


def _heading(kind, index, rotation):
    offset = (1, 0) if index < 0 else (-1, 0)
    if index == 0 and kind.startswith("switch_"):
        offset = (0, 1)
    if index == 1 and kind == "decoder_3":
        offset = (0, -1)
    return transform(offset, (0, 0), rotation)


def _pin(graph, pin, positions, rotations):
    rotation = rotations.get(pin.node, 0)
    kind = graph.nodes[pin.node]["kind"]
    point = transform(pin.offset, positions[pin.node], rotation)
    return point, transform(_heading(kind, pin.index, rotation), point)


def _shapes(graph, positions, rotations):
    return {
        node: footprint(graph.nodes[node]["kind"], point, rotations.get(node, 0))
        for node, point in positions.items() if graph.nodes[node]["kind"] != "decoder_pin"
    }


def escape_conflicts(graph, plan, positions, rotations, *, joint=True):
    """Reserve each connected terminal's required first track simultaneously."""
    occupied = set()
    errors = []
    for node, shape in _shapes(graph, positions, rotations).items():
        cells = shape.body | set(shape.inputs) | set(shape.outputs)
        if occupied & cells:
            errors.append(("footprint", node, min(occupied & cells)))
        occupied.update(cells)
    accesses = {}
    for net in plan.nets.values():
        for pin in (net.driver, *net.sinks):
            point, escape = _pin(graph, pin, positions, rotations)
            if escape in occupied:
                errors.append(("blocked_pin_escape", pin.node, escape))
            axis = int(point[0] == escape[0])
            if joint:
                claimed = accesses.setdefault((escape, axis), net.id)
                if claimed != net.id:
                    errors.append(("pin_escape_capacity", pin.node, escape))
    return errors


def _link_cost(graph, net, positions, rotations, *, saturated=True):
    source, source_escape = _pin(graph, net.driver, positions, rotations)
    cost = 0
    for pin in net.sinks:
        sink, sink_escape = _pin(graph, pin, positions, rotations)
        span = _distance(source_escape, sink_escape)
        # Directional terminal stubs plus a lower bound on remaining bends.
        turns = int(source_escape[0] != sink_escape[0] and source_escape[1] != sink_escape[1])
        if source_escape != sink_escape:
            turns += int(_distance(source, sink_escape) < span)
            turns += int(_distance(sink, source_escape) < span)
        cost += (max(2, span) if saturated else span) + 2 * turns
    return cost / len(net.sinks)


def _alternatives(graph, net, driver, positions, rotations, *, near_consumer=True):
    for sink in net.sinks if near_consumer else ():
        target, escape = _pin(graph, sink, positions, rotations)
        dx, dy = escape[0] - target[0], escape[1] - target[1]
        for gap in (2, 3, 4, 6):
            for lateral in (0, -2, 2, -4, 4):
                position = (target[0] + gap * dx - lateral * dy,
                            target[1] + gap * dy + lateral * dx)
                for rotation in (0, 1, 3, 2):
                    ox, oy = transform(net.driver.offset, (0, 0), rotation)
                    yield position[0] - ox, position[1] - oy, rotation
    if len(net.sinks) > 1:
        escapes = sorted(_pin(graph, sink, positions, rotations)[1] for sink in net.sinks)
        cx = escapes[len(escapes) // 2][0]
        cy = sorted(y for _, y in escapes)[len(escapes) // 2]
        for offset in (-4, -6, -8):
            yield cx + offset, cy, rotations.get(driver, 0)


def _peer_alternatives(graph, group, driver, positions, rotations):
    peer = next(node for node in group.members if node != driver)
    peer_shape = footprint(graph.nodes[peer]["kind"], positions[peer], rotations.get(peer, 0))
    own_shape = footprint(graph.nodes[driver]["kind"], (0, 0), rotations.get(driver, 0))
    x, y = positions[peer]
    output_x = peer_shape.output[0] - own_shape.output[0]
    for gap in (2, 3, 4, 6, 8):
        for column in (output_x, x - 2, x + 2):
            for row in (min(v for _, v in peer_shape.body) - max(v for _, v in own_shape.body) - gap,
                        max(v for _, v in peer_shape.body) - min(v for _, v in own_shape.body) + gap):
                yield column, row, rotations.get(driver, 0)


def _incident(plan):
    result = defaultdict(list)
    for net in plan.nets.values():
        for node in {net.driver.node, *(pin.node for pin in net.sinks)}:
            result[node].append(net)
    return result


def _bank_attachment(graph, plan, group, result, valid):
    original = {driver: result.positions[driver] for driver in group.movable}
    first = group.movable[0]
    primary = plan.nets[first]
    origin, _ = _pin(graph, primary.sinks[0], result.positions, result.rotations)
    nets = [plan.nets[driver] for driver in group.movable]
    anchors = {
        net.id: _pin(graph, net.sinks[0], result.positions, result.rotations)[0] for net in nets
    }
    previous = sum(_link_cost(graph, net, result.positions, result.rotations) for net in nets)
    best = None
    rotation = result.rotations.get(first, 0)
    if any(result.rotations.get(driver, 0) != rotation for driver in group.movable):
        return []
    for x, y, candidate_rotation in _alternatives(
        graph, primary, first, result.positions, result.rotations,
    ):
        if candidate_rotation != rotation:
            continue
        updated = {driver: (x + anchor[0] - origin[0], y + anchor[1] - origin[1])
                   for driver, anchor in anchors.items()}
        trial = result.positions | updated
        try:
            cost = sum(_link_cost(graph, net, trial, result.rotations) for net in nets)
            if cost >= previous or (best and cost >= best[0]):
                continue
            if valid(trial, result.rotations, group.members):
                best = cost, updated
        except GeometryError:
            continue
    if best is None:
        return []
    cost, updated = best
    result.positions.update(updated)
    return [{"group": group.id, "component": driver, "from": original[driver], "to": point,
             "rotation": rotation, "initial_access_cost": previous, "access_cost": cost}
            for driver, point in updated.items() if point != original[driver]]


def propose_affinity_geometry(graph, plan, positions, rotations, *, recognition=None, allow_rotations=True):
    """Generate one composite initial candidate without mutating any Stage 2 state."""
    result = AffinityGeometry(dict(positions), dict(rotations), [])
    incident = _incident(plan)
    existing_conflicts = set(escape_conflicts(graph, plan, positions, rotations))
    input_edge = output_edge = None
    for node, shape in _shapes(graph, positions, rotations).items():
        kind = graph.nodes[node]["kind"]
        if kind == "cc_input":
            edge = max(x for x, _ in shape.body | set(shape.outputs))
            input_edge = edge if input_edge is None else max(input_edge, edge)
        elif kind == "cc_output":
            edge = min(x for x, _ in shape.body | set(shape.inputs))
            output_edge = edge if output_edge is None else min(output_edge, edge)

    def valid(trial, orientation, movers):
        for node in movers:
            kind = graph.nodes[node]["kind"]
            shape = footprint(kind, trial[node], orientation.get(node, 0))
            xs = [x for x, _ in shape.body | set(shape.inputs + shape.outputs)]
            if ((input_edge is not None and min(xs) < input_edge + 2)
                    or (output_edge is not None and max(xs) > output_edge - 2)):
                return False
        if recognition and mandatory_failures(check_invariants(graph, recognition, trial)):
            return False
        conflicts = set(escape_conflicts(graph, plan, trial, orientation))
        return conflicts <= existing_conflicts and not any(issue[1] in movers for issue in conflicts)

    for group in plan.groups:
        if group.mode == "bank_attach":
            changes = _bank_attachment(graph, plan, group, result, valid)
            result.changes.extend(changes)
            continue
        # Functional peers share one coordinate frame. Keep one anchor fixed
        # while constructing the alternate coordinate of its peer.
        driver = group.movable[0]
        active_position, active_rotation = result.positions[driver], result.rotations.get(driver, 0)
        nets = incident[driver]
        focus = plan.nets[driver] if group.mode != "functional" else None
        near_consumer = True
        if focus and len(focus.sinks) > 1:
            points = [_pin(graph, pin, result.positions, result.rotations)[0] for pin in focus.sinks]
            near_consumer = max(_distance(left, right) for left in points for right in points) <= 24
        options = (_alternatives(graph, focus, driver, result.positions, result.rotations,
                                 near_consumer=near_consumer)
                   if focus else _peer_alternatives(graph, group, driver,
                                                    result.positions, result.rotations))

        def cost():
            overall = sum(_link_cost(graph, net, result.positions, result.rotations) for net in nets)
            if focus:
                local = _link_cost(graph, focus, result.positions, result.rotations)
                return local, overall
            peer = group.members[1]
            left = footprint(graph.nodes[driver]["kind"], result.positions[driver],
                             result.rotations.get(driver, 0))
            right = footprint(graph.nodes[peer]["kind"], result.positions[peer],
                              result.rotations.get(peer, 0))
            return max(6, _distance(left.output, right.output)) + overall, overall

        baseline = cost()
        ranked = []
        for order, (x, y, rotation) in enumerate(dict.fromkeys(options)):
            if rotation and not allow_rotations:
                continue
            result.positions[driver] = (x, y)
            result.rotations[driver] = rotation
            try:
                score = cost()
                if score < baseline:
                    ranked.append((score, order, x, y, rotation))
            except GeometryError:
                continue
        chosen = None
        for score, _, x, y, rotation in sorted(ranked):
            result.positions[driver] = (x, y)
            result.rotations[driver] = rotation
            try:
                if valid(result.positions, result.rotations, (driver,)):
                    chosen = ((x, y), rotation, score)
                    break
            except GeometryError:
                continue
        if chosen is None:
            result.positions[driver] = active_position
            if driver in rotations:
                result.rotations[driver] = active_rotation
            else:
                result.rotations.pop(driver, None)
        else:
            point, rotation, score = chosen
            result.changes.append({
                "group": group.id, "component": driver, "from": active_position, "to": point,
                "rotation": rotation, "initial_access_cost": baseline, "access_cost": score,
            })
    return result


def _wire_edges(wires):
    adjacency = defaultdict(lambda: defaultdict(set))
    for wire in wires:
        net = wire.get("net_id")
        if net is None:
            continue
        for (x, y), (u, v) in zip(wire["points"], wire["points"][1:]):
            dx, dy = (u > x) - (u < x), (v > y) - (v < y)
            for step in range(abs(u - x) + abs(v - y)):
                start = (x + dx * step, y + dy * step)
                end = (start[0] + dx, start[1] + dy)
                adjacency[net][start].add(end)
                adjacency[net][end].add(start)
    return adjacency


def _route_path(adjacency, source, sink):
    previous = {source: None}
    queue = deque([source])
    while queue and sink not in previous:
        point = queue.popleft()
        for neighbor in sorted(adjacency.get(point, ())):
            if neighbor not in previous:
                previous[neighbor] = point
                queue.append(neighbor)
    if sink not in previous:
        return None
    headings = []
    while (point := previous[sink]) is not None:
        headings.append((sink[0] - point[0], sink[1] - point[1]))
        sink = point
    return len(headings), sum(left != right for left, right in zip(headings, headings[1:]))


def affinity_metrics(graph, plan, positions, rotations, wires):
    adjacency = _wire_edges(wires)
    samples = defaultdict(list)
    lengths = Counter({net: sum(map(len, edges.values())) // 2 for net, edges in adjacency.items()})
    dispersion = []
    for group in plan.groups:
        points = [_pin(graph, pin, positions, rotations)[0]
                  for net in plan.nets.values() for pin in (net.driver, *net.sinks)
                  if (pin.node, pin.index) in group.boundary_ports]
        if points:
            dispersion.append(sum(_distance(left, right) for left in points for right in points)
                              / len(points) ** 2)
    for edge in plan.dependencies:
        if edge.mode not in {"attach", "strong"} and "exclusive_consumer_affinity" not in edge.sources:
            continue
        source, _ = _pin(graph, edge.driver, positions, rotations)
        for pin in edge.sinks:
            sink, _ = _pin(graph, pin, positions, rotations)
            distance = _distance(source, sink)
            samples["exclusive_consumer_distance"].append(distance)
            if edge.mode == "attach":
                samples["auxiliary_attachment_distance"].append(distance)
            route = _route_path(adjacency.get(edge.net, {}), source, sink)
            if route is None or edge.mode not in {"attach", "strong"}:
                continue
            length, turns = route
            samples["local_dependency_wire_length"].append(length)
            samples["local_dependency_turns"].append(turns)
            if distance:
                samples["actual_detour_ratio"].append(length / distance)
            if edge.mode == "attach":
                samples["auxiliary_direct_rate"].append(int(turns == 0 and length == distance))
    internal = {net for group in plan.groups for net in group.internal_nets}
    boundary = {net for group in plan.groups for net in group.boundary_nets} - internal
    result = {}
    for key in ("exclusive_consumer_distance", "auxiliary_attachment_distance",
                "actual_detour_ratio", "auxiliary_direct_rate"):
        values = samples[key]
        result[key] = sum(values) / len(values) if values else None
    for key in ("local_dependency_wire_length", "local_dependency_turns"):
        result[key] = sum(samples[key]) if samples[key] else None
    result.update(
        functional_group_dispersion=sum(dispersion) / len(dispersion) if dispersion else None,
        intra_group_wire_length=sum(lengths[n] for n in internal) if plan.groups and adjacency else None,
        inter_group_wire_length=sum(lengths[n] for n in boundary) if plan.groups and adjacency else None,
        blocked_pin_escape_count=sum(issue[0] != "footprint" for issue in
                                     escape_conflicts(graph, plan, positions, rotations)),
        affinity_conflict_count=len(plan.conflicts),
        movement_ownership_conflict_count=sum(bool(x["owners"]) for x in plan.conflicts),
    )
    return result


def component_area(graph, positions, rotations):
    points = {point for shape in _shapes(graph, positions, rotations).values()
              for point in (*shape.body, *shape.inputs, *shape.outputs)}
    if not points:
        return 0
    xs, ys = zip(*points)
    return (max(xs) - min(xs) + 1) * (max(ys) - min(ys) + 1)


def describe_groups(graph, plan, positions, rotations, changes):
    shapes = _shapes(graph, positions, rotations)
    return [{
        **asdict(group),
        "geometry_candidates": [change for change in changes if change["group"] == group.id],
        "footprints": {node: sorted(shapes[node].body | set(shapes[node].inputs + shapes[node].outputs))
                       for node in group.members if node in shapes},
        "pin_access": [
            {"node": pin.node, "index": pin.index, "net": net,
             "point": point, "escape": escape}
            for net in sorted(set(group.internal_nets + group.boundary_nets))
            for pin in (plan.nets[net].driver, *plan.nets[net].sinks)
            if pin.node in group.members
            for point, escape in [_pin(graph, pin, positions, rotations)]
        ],
    } for group in plan.groups]
