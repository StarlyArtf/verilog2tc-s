"""Measured local corridors backed by SpacingPlan variables."""

from dataclasses import asdict, dataclass
from itertools import combinations

from .tc_geometry import footprint, transform
from .tc_physical_geometry import wire_edges
from .tc_routing_skeleton import RoutingChannel, TrackRequest, assign_ordered_tracks
from .tc_spacing import SpacingPlan
from .tc_topology import bus_groups


@dataclass(frozen=True)
class MacroChannel:
    id: str
    axis: int
    fixed: frozenset
    movable: frozenset
    low: int
    high: int
    along: tuple[int, int]

    @property
    def width(self):
        return self.high - self.low - 1


@dataclass(frozen=True)
class RoutingDemandFeedback:
    channel_id: str
    scope_id: str
    required_capacity: int
    available_capacity: int
    peak_usage: int
    affected_net_ids: tuple
    overflow: tuple
    occupied_lanes: tuple
    blocked_points: tuple
    expansion: int
    contraction: int
    cause: str
    tracks: tuple


def _bounds(graph, nodes, xy, rotations):
    points = []
    for node in nodes:
        shape = footprint(graph.nodes[node]["kind"], xy[node], rotations.get(node, 0))
        points.extend((*shape.body, *shape.inputs, *shape.outputs))
    xs, ys = zip(*points)
    return (min(xs), min(ys)), (max(xs), max(ys))


def local_channels(graph, tree, xy, rotations, *, limit=16):
    groups = [(item, _bounds(graph, item.leaves, xy, rotations)) for item in tree.children]
    result = []
    for (left, (lmin, lmax)), (right, (rmin, rmax)) in combinations(groups, 2):
        for axis in (0, 1):
            lo, hi = max(lmin[1-axis], rmin[1-axis]), min(lmax[1-axis], rmax[1-axis])
            if hi-lo < 2:
                continue
            if lmax[axis] < rmin[axis]:
                fixed, moving, low, high = left, right, lmax[axis], rmin[axis]
            elif rmax[axis] < lmin[axis]:
                fixed, moving, low, high = right, left, rmax[axis], lmin[axis]
            else:
                continue
            if any(graph.nodes[node]["kind"].startswith("cc_") for node in moving.leaves):
                continue
            if 1 <= high-low-1 <= 16:
                result.append(MacroChannel(f"{fixed.id}>{moving.id}:{'xy'[axis]}", axis,
                                           fixed.leaves, moving.leaves, low, high, (lo, hi)))
    return tuple(sorted(result, key=lambda c: (c.width, c.id)))[:limit]


def _cell(channel, lane, along):
    return (lane, along) if channel.axis == 0 else (along, lane)


def _peak(intervals):
    events = {}
    for start, end in intervals:
        events[start] = events.get(start, 0) + 1
        events[end+1] = events.get(end+1, 0) - 1
    active = maximum = 0
    for coordinate in sorted(events):
        active += events[coordinate]
        maximum = max(maximum, active)
    return maximum


def measure_demand(channel, nets, contract, wires, required):
    """Allocate actual requests to legal closed intervals within this scope."""
    lo, hi = channel.along
    available = tuple(range(channel.low+1, channel.high))
    bounds = ((channel.low, lo, channel.high, hi) if channel.axis == 0 else
              (lo, channel.low, hi, channel.high))
    zone = RoutingChannel(channel.id, bounds, channel.axis == 0, available)
    blocked = contract.body_occupancy | contract.pin_occupancy
    local_blocked = tuple(sorted(_cell(channel, lane, point) for lane in available
                                 for point in range(lo, hi+1) if _cell(channel, lane, point) in blocked))
    requests = []
    occupied = set()
    parallel = {}
    fixed_edges = set()
    fixed_junctions = set()
    required_ids = set(required)
    indexed = {}
    for bus, bits in bus_groups(nets).items():
        if {net for _, net in bits} <= required_ids:
            for bit, net in bits:
                indexed.setdefault(net, (bus, bit))
    for wire in wires:
        if wire["net_id"] not in required_ids:
            fixed_junctions.update(wire["points"])
    for net_id, a, b in wire_edges(wires):
        normal, along = channel.axis, 1-channel.axis
        if a[normal] == b[normal] and a[normal] in available and lo <= min(a[along], b[along]) < hi:
            occupied.add(a[normal])
            position = min(a[along], b[along])
            parallel.setdefault(position, set()).add(net_id)
            if net_id not in required_ids:
                fixed_edges.add((a[normal], position))
    for net_id, (start, end) in sorted(required.items()):
        start, end = max(lo, start), min(hi, end)
        if net_id not in nets or end <= start:
            continue
        allowed = tuple(lane for lane in available if all(
            _cell(channel, lane, along) not in blocked | fixed_junctions
            for along in range(start, end+1)) and all(
            (lane, along) not in fixed_edges for along in range(start, end)))
        bus, bit = indexed.get(net_id, ("", 0))
        requests.append(TrackRequest(net_id, start, end, allowed, bus=bus, bit=bit))
    assignments, overflow = assign_ordered_tracks(zone, requests)
    required_capacity = _peak((request.start, request.end) for request in requests)
    occupied_peak = max(map(len, parallel.values()), default=0)
    capacity = len({lane for request in requests for lane in request.allowed}) if requests else len(available)
    expansion = min(2, required_capacity-len(available)) if (
        overflow and required_capacity > len(available) and not local_blocked and not fixed_edges
    ) else 0
    # Leave a clearance track and preserve measured peak demand.
    contraction = min(2, max(0, capacity-max(1, occupied_peak, required_capacity)-1)) if not overflow and not local_blocked else 0
    cause = ("CHANNEL_CAPACITY_EXCEEDED" if expansion else "FIXED_GEOMETRY_BLOCKED" if overflow and (local_blocked or fixed_edges)
             else "TRACK_ASSIGNMENT_FAILED" if overflow else "SPARE_CAPACITY" if contraction else "SATISFIED")
    return RoutingDemandFeedback(channel.id, channel.id, required_capacity, capacity, occupied_peak,
                                 tuple(request.net for request in requests), overflow,
                                 tuple(sorted(occupied)), local_blocked, expansion, contraction, cause,
                                 tuple((identity, track.coordinate) for identity, track in sorted(assignments.items())))


def requests_in_channel(channel, skeletons, nets, xy, rotations):
    result = {}
    for rail in skeletons:
        if rail.vertical != (channel.axis == 0) or not channel.low <= rail.lane <= channel.high:
            continue
        net = nets[rail.net_id]
        members = {net.driver.node, *(pin.node for pin in net.sinks)}
        if not members & channel.movable:
            continue
        along = [transform(pin.offset, xy[pin.node], rotations.get(pin.node, 0))[1-channel.axis]
                 for pin in (net.driver, *net.sinks)]
        result[rail.net_id] = (min(along), max(along))
    return result


def apply_feedback(config, channels, selected, feedback, xy, *, delta):
    """Materialize an independent channel decision into whole-Macro anchors."""
    plan = SpacingPlan(config.geometry)
    keys = {}
    for channel in channels:
        keys[channel.id] = plan.register_channel(
            channel.axis, channel.id, channel.movable, actual=channel.width, minimum=1,
            demand=feedback.required_capacity if channel.id == selected.id else 0,
        )
    key = keys[selected.id]
    old = plan.gap(*key)
    if delta > 0 and feedback.expansion >= delta and feedback.cause == "CHANNEL_CAPACITY_EXCEEDED":
        plan.expand(*key, delta, feedback.cause)
    elif delta < 0 and feedback.contraction >= -delta:
        plan.contract(*key, old+delta, "measured_unused_track")
    else:
        raise ValueError("No physical capacity evidence for this adjustment")
    actual = plan.gap(*key)-old
    dimension = selected.axis
    vector = (actual, 0) if dimension == 0 else (0, actual)
    updated = dict(xy)
    for node in selected.movable:
        x, y = xy[node]
        updated[node] = x+vector[0], y+vector[1]
    return updated, actual, tuple(asdict(item) for item in plan.snapshot())
