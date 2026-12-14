"""Compact a routed orthogonal board without changing wire topology."""
from collections import defaultdict
from heapq import heapify, heappop, heappush

from .tc_geometry import IO_CELL_SIZE, auxiliary_pins, footprint
from .tc_layout_invariants import PORT_KINDS
from .tc_regions import RIGID, selected_regions
from .tc_search_budget import checkpoint, timed


def _propagate(edges, shift, changed):
    """Apply all upper bounds implied by a set of smaller shifts."""
    queue = [(shift[u], u) for u in changed]
    heapify(queue)
    while queue:
        d, u = heappop(queue)
        if shift[u] != d:
            continue
        for v, slack in edges[u].items():
            if d+slack < shift[v]:
                shift[v] = d+slack
                heappush(queue, (shift[v], v))


def _bank_shifts(edges, limits, nodes, pitch):
    """Shrink a shared pitch without changing order, connectivity or pin offsets.

    For reduction d the ordered anchors must shift by base+i*d. Try the
    largest base allowed by the relaxed graph. If propagation then pushes
    any anchor below its target, lowering base cannot fix the relative
    conflict. Feasibility is monotone since zero reduction is always legal.
    """
    lo, hi = 0, pitch-1
    best = None
    while lo <= hi:
        checkpoint()
        d = (lo+hi)//2
        base = min(limits[u]-i*d for i, u in enumerate(nodes))
        if base >= 0:
            trial = limits.copy()
            for i, u in enumerate(nodes):
                trial[u] = base+i*d
            _propagate(edges, trial, nodes)
            if all(trial[u] == base+i*d for i, u in enumerate(nodes)):
                best, lo = trial, d+1
                continue
        hi = d-1
    if best is None:
        raise ValueError("No feasible shared register pitch")
    return best


def _slide(graph, recognition, positions, wires, axis, ignore_bodies):
    # All points of a component or a perpendicular track move together.
    # An axial wire may shorten or stretch between its existing vertices.
    parent = {}

    def root(p):
        parent.setdefault(p, p)
        while p != parent[p]:
            parent[p] = parent[parent[p]]
            p = parent[p]
        return p

    def bind(a, b):
        parent[root(b)] = root(a)

    ports = defaultdict(list)
    core = set()
    extents = []
    for node in graph.nodes:
        anchor = positions[node["id"]]
        kind = node["kind"]
        shape = footprint(kind, anchor)
        body = auxiliary_pins(kind, anchor) if ignore_bodies and kind not in PORT_KINDS else shape.body
        points = (*body, *shape.inputs, *shape.outputs)
        for p in points:
            bind(anchor, p)
        if kind in PORT_KINDS:
            ports[kind].append(anchor)
            bind(ports[kind][0], anchor)
        else:
            core.update(points)
            if ignore_bodies and axis == 0 and shape.body:
                xs = [p[0] for p in shape.body]
                extents.append((anchor, anchor[0]-min(xs)+1, max(xs)-anchor[0]+1))

    rigid = [item for item in selected_regions(recognition.root) if item.kind in RIGID]
    # Optimize the longest bank on this axis. Keep other patterns intact.
    banks = []
    for region in rigid:
        if ignore_bodies and region.kind == "register_bank" and len(region.nodes) > 1:
            anchors = [positions[i] for i in region.nodes]
            pitch = anchors[1][axis]-anchors[0][axis]
            if abs(pitch) > 1 and all(p[1-axis] == anchors[0][1-axis] for p in anchors):
                banks.append((abs(pitch)*(len(anchors)-1), region, abs(pitch),
                              anchors if pitch > 0 else anchors[::-1]))
    bank = max(banks, key=lambda item: item[0], default=None)
    for region in rigid:
        if bank is not None and region is bank[1]:
            continue
        for i in region.nodes:
            bind(positions[region.nodes[0]], positions[i])

    vertices = set()
    for wire in wires:
        points = wire["points"]
        vertices.update(points)
        for a, b in zip(points, points[1:]):
            root(a)
            root(b)
            if a[0] != b[0] and a[1] != b[1]:
                # Preserve the slope and keep the entire diagonal together.
                dx = 1 if b[0] > a[0] else -1
                dy = 1 if b[1] > a[1] else -1
                for k in range(1, abs(b[0]-a[0])+1):
                    bind(a, (a[0]+dx*k, a[1]+dy*k))
            elif a[axis] == b[axis]:
                lo, hi = sorted((a[1-axis], b[1-axis]))
                for k in range(lo, hi+1):
                    bind(a, (a[0], k) if axis == 0 else (k, a[1]))

    # Along each scanline retain the order of bodies, pins, wire ends and
    # perpendicular tracks. An edge a -> b bounds shift[b] by shift[a]+slack.
    rows = defaultdict(list)
    lower = min(p[axis] for p in parent)
    shift = {}
    edges = defaultdict(dict)
    for p in parent:
        rows[p[1-axis]].append(p)
        key = root(p)
        shift[key] = min(shift.get(key, p[axis]-lower), p[axis]-lower)

    def separate(a, b, distance):
        slack = b[axis]-a[axis]-distance
        u, v = root(a), root(b)
        if u != v:
            if slack < 0:
                raise ValueError("Invalid blackbox separation before compaction")
            edges[u][v] = min(slack, edges[u].get(v, slack))

    for row in rows.values():
        row.sort()
        for a, b in zip(row, row[1:]):
            separate(a, b, 1)

    if axis == 0:
        left = ports["cc_input"]
        right = ports["cc_output"]
        if left and right:
            separate(left[0], right[0], IO_CELL_SIZE)
        # The pin rail is the limit for wires. Core footprints stay strictly inside.
        if left:
            pin = footprint("cc_input", left[0]).output
            for p in core | vertices:
                separate(pin, p, int(p in core))
            for anchor, distance, _ in extents:
                separate(pin, anchor, distance)
        if right:
            pin = footprint("cc_output", right[0]).inputs[0]
            for p in core | vertices:
                separate(p, pin, int(p in core))
            for anchor, _, distance in extents:
                separate(anchor, pin, distance)

    from .tc_pin_map import pin_plan
    if pin_plan(graph):
        for anchors in ports.values():
            for anchor in anchors:
                shift[root(anchor)] = 0
    _propagate(edges, shift, shift)
    if bank is not None:
        shift = _bank_shifts(edges, shift, [root(p) for p in bank[3]], bank[2])

    def move(p):
        delta = shift[root(p)]
        return (p[0]-delta, p[1]) if axis == 0 else (p[0], p[1]-delta)

    result = []
    for wire in wires:
        points = [move(p) for p in wire["points"]]
        result.append({**wire, "points": points, "start": points[0], "end": points[-1]})
    return {i: move(p) for i, p in positions.items()}, result


@timed("refinement")
def compact(graph, recognition, positions, wires, axes, *, ignore_bodies=False):
    for axis in axes:
        checkpoint()
        positions, wires = _slide(graph, recognition, positions, wires, axis, ignore_bodies)
    return positions, wires
