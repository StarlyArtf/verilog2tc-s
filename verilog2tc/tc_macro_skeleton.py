"""Real-net spatial hypergraph and pin-anchored skeleton proposals."""

from dataclasses import dataclass, replace
from statistics import median_low

from .tc_geometry import GeometryError, footprint, transform
from .tc_macro_placement import _footprint_cells, _space_available
from .tc_routing_skeleton import RoutingChannel, TrackRequest, assign_ordered_tracks
from .tc_topology import bus_groups


@dataclass(frozen=True)
class MacroEndpoint:
    macro: str
    node: int
    pin: int


@dataclass(frozen=True)
class MacroNet:
    net_id: int
    width: int
    scope: str
    driver: MacroEndpoint
    loads: tuple[MacroEndpoint, ...]
    roles: tuple[str, ...]
    fanout: int


@dataclass(frozen=True)
class MacroSkeleton:
    net_id: int
    scope: str
    kind: str
    vertical: bool
    lane: int
    start: int
    end: int

    def point(self, along):
        return (self.lane, along) if self.vertical else (along, self.lane)


@dataclass(frozen=True)
class SkeletonProposal:
    id: str
    mode: str
    moves: tuple
    positions: dict
    spine: tuple[MacroSkeleton, ...]
    estimate: tuple


def build_macro_hypergraph(graph, tree, nets):
    def scope_for(branch, terminals):
        child = next((child for child in branch.children if terminals <= child.leaves), None)
        return scope_for(child, terminals) if child is not None and child.children else branch

    edges = []
    bundled = {net for bits in bus_groups(nets).values() for _, net in bits}
    for net in nets.values():
        terminals = {net.driver.node, *(pin.node for pin in net.sinks)}
        branch = scope_for(tree, terminals)
        owners = {node: child.id for child in branch.children for node in child.leaves}
        endpoints = [MacroEndpoint(owners.get(pin.node, branch.id), pin.node, pin.index)
                     for pin in (net.driver, *net.sinks)]
        if len({point.macro for point in endpoints}) < 2:
            continue
        roles = ["point_to_point" if len(net.sinks) == 1 else "broadcast"]
        if net.role in {"CLOCK", "RESET", "CONTROL", "ENABLE"}:
            roles.append(net.role.lower())
        elif len({point.macro for point in endpoints[1:]}) > 1:
            roles.append("shared_operand")
        if net.feedback:
            roles.append("feedback")
        if any(graph.nodes[pin.node]["kind"].startswith("mux_") for pin in net.sinks):
            roles.append("selector" if all(pin.index == 0 for pin in net.sinks) else "result_convergence")
        if branch.kind == "carry_chain":
            roles.append("carry")
        if branch.kind in {"attach", "strong"}:
            roles.append("local_dependency")
        if net.id in bundled:
            roles.append("logical_bundle")
        edges.append(MacroNet(net.id, net.width, branch.id, endpoints[0], tuple(endpoints[1:]),
                              tuple(roles), len(net.sinks)))
    return tuple(edges)


def _point(pin, positions, rotations):
    return transform(pin.offset, positions[pin.node], rotations.get(pin.node, 0))


def plan_skeletons(edges, nets, positions, rotations, *, variant=0):
    result = []
    for edge in edges:
        if "local_dependency" in edge.roles or "carry" in edge.roles:
            continue
        net = nets[edge.net_id]
        driver = _point(net.driver, positions, rotations)
        loads = [_point(pin, positions, rotations) for pin in net.sinks]
        # A short shared connection stays local. Wide native data is one signal.
        if len(loads) == 1 and "result_convergence" not in edge.roles:
            continue
        xs, ys = zip(driver, *loads)
        vertical = max(ys) - min(ys) >= max(xs) - min(xs)
        if variant == 2:
            vertical = not vertical
        axis = 0 if vertical else 1
        normal = [point[axis] for point in loads]
        along = [point[1-axis] for point in (driver, *loads)]
        center = median_low(normal)
        lane = (center + driver[axis]) // 2
        if variant == 1:
            lane += 3 if driver[axis] <= center else -3
        spread = max(along) - min(along)
        if edge.fanout < 4 and spread < 12:
            kind = "LOCAL_BRANCH"
        elif min(normal) < lane < max(normal):
            kind = "DOUBLE_SIDED_SPINE"
        elif "logical_bundle" in edge.roles:
            kind = "ORDERED_BUNDLE"
        else:
            kind = "TRUNK_AND_BRANCH"
        if spread:
            result.append(MacroSkeleton(edge.net_id, edge.scope, kind, vertical, lane,
                                        min(along), max(along)))
    return tuple(result)


def _distance(left, right):
    return abs(left[0] - right[0]) + abs(left[1] - right[1])


def placement_offsets(members, nets, positions, rotations, skeletons, *, mode):
    rails = {rail.net_id: rail for rail in skeletons}
    sources, sinks = [], []
    for net in nets.values():
        external = [_point(pin, positions, rotations) for pin in net.sinks if pin.node not in members]
        if net.driver.node in members and external:
            output = _point(net.driver, positions, rotations)
            sinks.extend((goal[0]-output[0]-4, goal[1]-output[1]) for goal in external)
        elif net.driver.node not in members and net.id in rails and net.role not in {"CLOCK", "RESET"}:
            rail = rails[net.id]
            for pin in net.sinks:
                if pin.node not in members:
                    continue
                point = _point(pin, positions, rotations)
                axis = 0 if rail.vertical else 1
                along = max(rail.start, min(rail.end, point[1-axis]))
                target = list(rail.point(along))
                target[axis] += 3 if point[axis] >= rail.lane else -3
                sources.append((target[0]-point[0], target[1]-point[1]))
    if not sources and (mode == "source" or not sinks):
        return ()

    def middle(points):
        return tuple(median_low(values) for values in zip(*points))

    offsets = []
    if sources:
        offsets.append(("source", middle(sources)))
    if mode != "source" and sinks:
        offsets.append(("sink", middle(sinks)))
        if sources:
            a, b = middle(sources), middle(sinks)
            offsets.insert(0, ("bidirectional", ((a[0]+b[0])//2, (a[1]+b[1])//2)))
    return tuple(offsets)


def _groups(tree):
    for node in tree.children:
        if node.children:
            yield node
            if node.kind == "connected_region":
                yield from (child for child in node.children if child.children)
        elif node.kind == "primitive":
            yield node


def _axis_cost(nets, positions, rotations):
    span = 0
    for net in nets.values():
        points = [_point(pin, positions, rotations) for pin in (net.driver, *net.sinks)]
        xs, ys = zip(*points)
        span += max(xs)-min(xs)+max(ys)-min(ys)
    return span


def _order_inversions(nets, positions, rotations):
    pairs = [(_point(net.driver, positions, rotations)[1],
              _point(net.sinks[0], positions, rotations)[1])
             for net in nets.values() if len(net.sinks) == 1
             and not net.feedback and net.role not in {"CLOCK", "RESET", "CONTROL", "ENABLE"}]
    return sum((a-c)*(b-d) < 0 for i, (a, b) in enumerate(pairs) for c, d in pairs[i+1:])


def propose_placements(graph, tree, nets, positions, rotations, skeleton_sets, *,
                       ordered=False, bidirectional=False, joint=False, limit=4):
    proposals = []
    groups = tuple(_groups(tree))
    roles = ("cc_input", "cc_output")
    mode = "bidirectional" if bidirectional else "source"
    seen = set()
    original_inversions = _order_inversions(nets, positions, rotations) if ordered else 0

    def append(label, origin, changes, rails):
        updated = dict(positions)
        moved = set()
        for group_id, members, (dx, dy) in changes:
            if moved & members:
                return
            moved.update(members)
            for node in members:
                x, y = positions[node]
                updated[node] = x+dx, y+dy
        key = tuple(sorted(updated.items()))
        if key in seen or all(updated[node] == positions[node] for node in moved):
            return
        try:
            occupied = set().union(*_footprint_cells(graph, positions, rotations, positions.keys()-moved))
            if not _space_available(graph, updated, rotations, moved, occupied):
                return
            span = _axis_cost(nets, updated, rotations)
            inversions = _order_inversions(nets, updated, rotations) if ordered else 0
        except GeometryError:
            return
        if origin == "ordered_swap" and inversions >= original_inversions:
            return
        seen.add(key)
        proposals.append(SkeletonProposal(label, origin, changes, updated, rails, (span, inversions)))

    for index, rails in enumerate(skeleton_sets):
        if not rails:
            continue
        options = []
        for group in groups:
            if any(graph.nodes[node]["kind"] in roles for node in group.leaves):
                continue
            offsets = placement_offsets(group.leaves, nets, positions, rotations, rails, mode=mode)
            for origin, (dx, dy) in offsets:
                # Source/sink anchors can span the board. The shorter fractions
                # offer room when a whole anchored translation overlaps a peer.
                for divisor in (1, 2, 4):
                    offset = int(dx/divisor), int(dy/divisor)
                    if offset == (0, 0):
                        continue
                    change = group.id, group.leaves, offset
                    label = f"spine:{index}:{group.id}:{origin}:{divisor}"
                    append(label, origin, (change,), rails)
                    if divisor == 2 and group.children:
                        options.append(change)
        if ordered and index == 0:
            movable = [group for group in groups if group.children and not any(
                graph.nodes[node]["kind"] in roles for node in group.leaves
            )]
            candidates = []
            for i, left in enumerate(movable):
                a = min(positions[node] for node in left.leaves)
                for right in movable[i+1:]:
                    if left.leaves & right.leaves:
                        continue
                    b = min(positions[node] for node in right.leaves)
                    gap = _distance(a, b)
                    if 0 < gap <= 24:
                        candidates.append((gap, left.id, right.id, left, right, a, b))
            for _, _, _, left, right, a, b in sorted(candidates)[:8]:
                dx, dy = b[0] - a[0], b[1] - a[1]
                append(f"ordered:{left.id}:{right.id}", "ordered_swap",
                       ((left.id, left.leaves, (dx, dy)),
                        (right.id, right.leaves, (-dx, -dy))), rails)
        if joint:
            for i, first in enumerate(options[:10]):
                for second in options[i+1:12]:
                    append(f"joint:{index}:{first[0]}:{second[0]}", "joint", (first, second), rails)
        # A pure fanout board has no core to move. Its complete output bank
        # can legally translate relative to the input, preserving bit order.
        outputs = frozenset(node["id"] for node in graph.nodes if node["kind"] == "cc_output")
        if len(outputs) >= 3 and all(node["kind"] in roles for node in graph.nodes):
            for rail in rails[:1]:
                if rail.vertical:
                    x = positions[min(outputs)][0]
                    shift = max(-8, min(8, rail.lane + 8 - x))
                    append(f"spine:{index}:output-bank", "source",
                           (("output-bank", outputs, (shift, 0)),), rails)
    ordered_proposals = sorted(proposals, key=lambda p: (sum(p.estimate), p.estimate, p.id))
    selected = []
    modes = (("joint", "ordered_swap", "bidirectional", "source", "sink") if joint else
             ("ordered_swap", "bidirectional", "source", "sink") if ordered else
             ("bidirectional", "source", "sink") if bidirectional else ("source",))
    for kind in modes:
        candidate = next((p for p in ordered_proposals if p.mode == kind and p not in selected), None)
        if candidate:
            selected.append(candidate)
    selected.extend(p for p in ordered_proposals if p not in selected)
    return tuple(selected[:limit])


def assign_channels(skeletons, nets, positions, rotations, blocked=()):
    """Assign closed intervals on physical lanes near the planned spine."""
    groups = {}
    for rail in skeletons:
        if rail.kind == "LOCAL_BRANCH":
            continue
        net = nets[rail.net_id]
        axis = 0 if rail.vertical else 1
        pin_points = [_point(pin, positions, rotations) for pin in (net.driver, *net.sinks)]
        along = [point[1-axis] for point in pin_points]
        start, end = min(along), max(along)
        if end <= start:
            continue
        region = (rail.scope, rail.vertical)
        groups.setdefault(region, []).append((replace(rail, start=start, end=end), pin_points))
    assigned, report = {}, []
    occupied_intervals = {}
    buses = bus_groups(nets)
    for (scope, vertical), members in sorted(groups.items()):
        selected_ids = {rail.net_id for rail, _ in members}
        by_net = {}
        for bus, members_bits in buses.items():
            if {net for _, net in members_bits} <= selected_ids:
                for bit, net in members_bits:
                    by_net.setdefault(net, (bus, bit))
        available = tuple(sorted({rail.lane+offset for rail, _ in members
                                  for offset in (0,-1,1,-2,2,-3,3)}))
        lo, hi = min(rail.start for rail, _ in members), max(rail.end for rail, _ in members)
        bounds = (min(available), lo, max(available), hi) if vertical else (
            lo, min(available), hi, max(available))
        channel = RoutingChannel(f"{scope}:{'vertical' if vertical else 'horizontal'}", bounds, vertical, available)
        requests = []
        for rail, _ in members:
            allowed = tuple(lane for lane in available
                            if all(rail.end < first or last < rail.start
                                   for first, last in occupied_intervals.get((vertical, lane), ()))
                            and all(((lane, along) if vertical else (along, lane)) not in blocked
                                    for along in range(rail.start, rail.end+1)))
            bus, bit = by_net.get(rail.net_id, ("", 0))
            requests.append(TrackRequest(rail.net_id, rail.start, rail.end, allowed, rail.lane, bus, bit,
                                         priority=int(nets[rail.net_id].high_fanout)))
        tracks, overflow = assign_ordered_tracks(channel, requests)
        assigned.update(tracks)
        for track in tracks.values():
            occupied_intervals.setdefault((vertical, track.coordinate), []).append((track.start, track.end))
        report.append({"id": channel.id, "bounds": bounds, "vertical": vertical, "tracks": available,
                       "required": len(requests), "reserved": len(tracks), "overflow": overflow,
                       "mapping": sorted((net, track.coordinate) for net, track in tracks.items())})
    return assigned, report
