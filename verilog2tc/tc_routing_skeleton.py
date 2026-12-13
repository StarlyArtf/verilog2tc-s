"""Routing guides and physical track reservations for schematic layout."""

from dataclasses import dataclass

from .tc_layout_config import RoutingWeights
from .tc_topology import bus_groups


def build_skeleton(recognition, slots) -> dict:
    main = [
        {
            "net": int(node),
            "position": list(slots[node]),
            "role": recognition.nets[node].role if node in recognition.nets else "STATE",
        }
        for node in recognition.datapath
        if node in slots
    ]
    control = [
        {
            "net": int(net_id),
            "role": recognition.nets[net_id].role,
            "positions": [list(slots[pin.node]) for pin in recognition.nets[net_id].sinks
                          if pin.node in slots],
        }
        for net_id in recognition.control
        if net_id in recognition.nets
    ]
    feedback = [
        {
            "net": int(net_id),
            "driver": list(slots.get(recognition.nets[net_id].id, (0, 0))),
            "loads": [list(slots[pin.node]) for pin in recognition.nets[net_id].sinks
                      if pin.node in slots],
        }
        for net_id in recognition.feedback
        if net_id in recognition.nets
    ]
    buses = [
        {
            "name": name,
            "nets": [int(net_id) for _, net_id in bits],
            "positions": [list(slots[net_id]) for _, net_id in bits if net_id in slots],
        }
        for name, bits in (bus_groups(recognition.nets) | recognition.logical_buses).items()
    ]
    fanout = [
        {
            "net": int(net.id),
            "driver": list(slots.get(net.id, (0, 0))),
            "loads": [list(slots[pin.node]) for pin in net.sinks if pin.node in slots],
        }
        for net in recognition.nets.values() if net.high_fanout
    ]
    return {
        "kind": "routing_skeleton",
        "main_datapath": main,
        "control_spines": control,
        "feedback_corridors": feedback,
        "data_buses": buses,
        "logical_buses": recognition.logical_buses,
        "fanout_trunks": fanout,
        "all_net_ids": sorted(recognition.nets),
    }


@dataclass(frozen=True)
class SchematicTrack:
    net: int
    kind: str
    vertical: bool
    coordinate: int
    start: int
    end: int
    endpoints: tuple
    demand: int = 1
    capacity: int = 1

    def point(self, along):
        return (self.coordinate, along) if self.vertical else (along, self.coordinate)

    def contains(self, point):
        normal, along = point if self.vertical else point[::-1]
        return normal == self.coordinate and self.start <= along <= self.end

    def report(self, actual):
        return {
            "net": self.net, "kind": self.kind, "direction": "vertical" if self.vertical else "horizontal",
            "start": self.point(self.start), "end": self.point(self.end),
            "demand": self.demand, "capacity": self.capacity,
            "access": ["left", "right"] if self.vertical else ["above", "below"],
            "actual": actual,
            "connected": list(self.endpoints) if actual else [],
            "pending": [] if actual else list(self.endpoints),
        }


def measure_logical_bus_tracks(tracks, geometry):
    """Clip guided spans to actual same-net segments retained in v16 readback."""
    active = [track for track in tracks if track["kind"] == "Logical Bus" and track["actual"]]
    if not active:
        return
    networks = {point: net for net in geometry.nets for point in net["endpoints"]}
    for track in active:
        driver = geometry.footprints[track["net"]].output
        axis = int(track["direction"] == "vertical")
        a, b = track["actual"]
        lower, upper = sorted((a[axis], b[axis]))
        lane = a[1-axis]
        spans = []
        for wire in networks[driver]["wires"]:
            for left, right in zip(wire["points"], wire["points"][1:]):
                if left[1-axis] != lane or right[1-axis] != lane:
                    continue
                lo, hi = sorted((left[axis], right[axis]))
                lo, hi = max(lo, lower), min(hi, upper)
                if lo < hi:
                    spans.append((lo, hi))
        runs = []
        for lo, hi in sorted(spans):
            if runs and lo <= runs[-1][1]:
                runs[-1] = (runs[-1][0], max(runs[-1][1], hi))
            else:
                runs.append((lo, hi))
        if runs:
            lo, hi = max(runs, key=lambda pair: pair[1]-pair[0])
            track["actual"] = [(lane, lo), (lane, hi)] if axis else [(lo, lane), (hi, lane)]
        else:
            track["actual"] = None
            track["pending"] = track["connected"]
            track["connected"] = []


def reserve_schematic_tracks(graph, recognition, plan, *, displacement=0, use_logical_buses=True, weights=None):
    """Allocate electrical nets to physical rows or columns before pin placement."""
    from .tc_layout_invariants import PORT_KINDS

    weights = weights or RoutingWeights()
    positions = plan.seeds | plan.ports
    x0, y0, x1, y1 = plan.core
    left = min((x for x, _ in positions.values()), default=0)
    right = max((x for x, _ in positions.values()), default=0)
    top = min((y for _, y in positions.values()), default=0) - 5
    bottom = max((y for _, y in positions.values()), default=0) + 5
    # Mid-column lanes stay outside the movable pin envelopes.
    first_col = min((x for x, _ in plan.seeds.values()), default=0)
    columns = [x + plan.pitch//2 for x in range(first_col, x1, plan.pitch)]
    tracks = {}

    def lane_available(vertical, lane, lo, hi):
        if any(own.vertical == vertical and own.coordinate == lane and
               own.start <= hi and lo <= own.end for own in tracks.values()):
            return False
        return not any((abs(p[0]-lane) <= 4 and lo-5 <= p[1] <= hi+5) if vertical else
                       (abs(p[1]-lane) <= 5 and lo-4 <= p[0] <= hi+4) for p in positions.values())

    def make_track(net, kind, vertical, lane, lo, hi):
        endpoints = ((net.id, -1), *((pin.node, pin.index) for pin in net.sinks))
        return SchematicTrack(net.id, kind, vertical, lane, lo, hi, endpoints)

    def allocate(net, kind, vertical, choices, lo, hi):
        for lane in choices:
            lane += displacement
            if lane_available(vertical, lane, lo, hi):
                tracks[net.id] = make_track(net, kind, vertical, lane, lo, hi)
                break

    def pin_point(pin):
        x, y = positions[pin.node]
        dx, dy = pin.offset
        return x+dx, y+dy

    def ordered_bundle(nets, vertical):
        # Choose monotonic lanes as a group. The running prefix minimum
        # matches each member to a free coordinate without a routing search.
        axis = 0 if vertical else 1
        rows = []
        for net in nets:
            points = [pin_point(pin) for pin in (net.driver, *net.sinks)]
            normals = [p[axis] for p in points]
            along = [p[1-axis] for p in points]
            rows.append((net, normals, min(along)-2, max(along)+2))
        bundle_ids = {net.id for net in nets}
        projected_branches = []
        for other in recognition.nets.values():
            if other.id in bundle_ids:
                continue
            origin = pin_point(other.driver)
            for pin in other.sinks:
                target = pin_point(pin)
                first, last = sorted((origin[axis], target[axis]))
                projected_branches.append((other.id, first, last, target[1-axis]))

        lower = max(min(point[axis] for point in positions.values()) - 4,
                    min(min(normals) for _, normals, _, _ in rows) - plan.pitch)
        upper = min(max(point[axis] for point in positions.values()) + 4,
                    max(max(normals) for _, normals, _, _ in rows) + plan.pitch)
        separation = 2
        states = {lower-separation: (0, ())}
        for _, normals, lo, hi in rows:
            previous = iter(states.items())
            prior = next(previous, None)
            best = None
            next_states = {}
            for lane in range(lower, upper+1):
                while prior is not None and prior[0] <= lane-separation:
                    if best is None or prior[1] < best:
                        best = prior[1]
                    prior = next(previous, None)
                if best is None or not lane_available(vertical, lane+displacement, lo, hi):
                    continue
                coordinate = lane + displacement
                access = sum(abs(coordinate - normal) for normal in normals)
                # Estimate transverse approaches on the sink rows/columns.
                # Connections from the same net can share this run.
                crossings = {(net, along) for net, first, last, along in projected_branches
                             if first < coordinate < last and lo <= along <= hi}
                cost = weights.length * (hi-lo + access) + weights.crossing * len(crossings)
                next_states[lane] = (best[0] + cost, (*best[1], lane))
            if not next_states:
                return None
            states = next_states
        cost, lanes = min(states.values())
        return cost, [make_track(net, "Logical Bus", vertical, lane+displacement, lo, hi)
                      for (net, _, lo, hi), lane in zip(rows, lanes, strict=True)]

    if use_logical_buses:
        for members in recognition.logical_buses.values():
            nets = [recognition.nets[net] for _, net in members if net not in tracks]
            if len(nets) < 2:
                continue
            choices = [candidate for vertical in (True, False)
                       if (candidate := ordered_bundle(nets, vertical)) is not None]
            if choices:
                _, bundle = min(choices, key=lambda choice: choice[0])
                tracks.update((track.net, track) for track in bundle)

    for net in sorted(recognition.nets.values(), key=lambda net: (
        not net.feedback, graph.nodes[net.id]["kind"] != "cc_input", -len(net.sinks), net.id
    )):
        if net.id in tracks:
            continue
        endpoints = [positions[net.id], *(positions[pin.node] for pin in net.sinks)]
        xs, ys = zip(*endpoints)
        lo, hi = min(ys)-4, max(ys)+4
        source_type = graph.nodes[net.id]["kind"]
        if net.feedback:
            allocate(net, "Feedback Corridor", False, range(bottom+2, bottom+4+len(recognition.feedback)*2, 2),
                     min(xs)-5, max(xs)+5)
        elif source_type == "cc_input":
            allocate(net, "Input Access", True, range(left+5, x0, 2), lo, hi)
        elif all(graph.nodes[p.node]["kind"] == "cc_output" for p in net.sinks):
            allocate(net, "Output Access", True, range(right-5, x1, -2), lo, hi)
        elif net.high_fanout or len(net.sinks) >= 3:
            kind = "Control Spine" if net.id in recognition.control else "Shared Trunk"
            choices = sorted(columns, key=lambda lane: abs(lane-xs[0]))
            allocate(net, kind, True, choices, lo, hi)
            if net.id not in tracks:
                allocate(net, kind, False, range(top-2, top-4-2*len(recognition.nets), -2),
                         min(xs)-5, max(xs)+5)
        elif any(plan.region_of[net.id] != plan.region_of[p.node] and
                 not (plan.region_of[net.id].startswith("primitive ") and
                      plan.region_of[p.node].startswith("primitive ")) and
                 graph.nodes[p.node]["kind"] not in PORT_KINDS for p in net.sinks):
            choices = [lane for lane in columns if min(xs) < lane < max(xs)]
            allocate(net, "Inter-region Channel", True, choices, lo, hi)
    return tracks


@dataclass(frozen=True)
class RoutingChannel:
    id: str
    bounds: tuple
    vertical: bool
    tracks: tuple
    regions: tuple = ()

    @property
    def capacity(self):
        return len(self.tracks)


@dataclass(frozen=True)
class TrackRequest:
    net: int
    start: int
    end: int
    allowed: tuple | None = None
    preferred: int | None = None
    bus: str = ""
    bit: int = 0
    priority: int = 0


def assign_ordered_tracks(channel, requests):
    """Left-edge allocation with closed intervals and contiguous, ordered bus lanes."""
    from collections import defaultdict

    tracks = tuple(sorted(set(channel.tracks)))
    occupied = defaultdict(list)
    units = []
    buses = defaultdict(list)
    axis = int(channel.vertical)
    lo, hi = channel.bounds[axis], channel.bounds[axis + 2]
    for request in requests:
        if request.bus:
            buses[request.bus].append(request)
        else:
            units.append([request])
    units.extend(sorted(members, key=lambda r: (r.bit, r.net)) for members in buses.values())
    units.sort(key=lambda group: (-max(r.priority for r in group),
                                  min(r.start for r in group), tuple(r.net for r in group)))

    def fits(r, track):
        return (lo <= r.start < r.end <= hi and (r.allowed is None or track in r.allowed)
                and all(r.end < first or last < r.start for first, last in occupied[track]))

    assigned, overflow = {}, []
    for group in units:
        width = len(group)
        lanes = [tracks[i:i+width] for i in range(len(tracks)-width+1)]
        lanes.sort(key=lambda band: (sum(abs(x-r.preferred) for x,r in zip(band,group)
                                         if r.preferred is not None), band))
        chosen = next((band for band in lanes if all(fits(r,x) for r,x in zip(group,band))), None)
        if chosen is None:
            overflow.extend(r.net for r in group)
            continue
        for r, lane in zip(group,chosen,strict=True):
            occupied[lane].append((r.start,r.end))
            assigned[r.net] = SchematicTrack(r.net, channel.id, channel.vertical, lane,
                                              r.start, r.end, ())
    return assigned, tuple(sorted(overflow))

