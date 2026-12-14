"""Blackbox octilinear connections with electrically transparent bends."""
from collections import Counter, defaultdict

from .tc_geometry import auxiliary_pins, cleanup_wires, footprint
from .tc_search_budget import checkpoint, timed


def alternatives(a, b):
    """One diagonal, or a diagonal and a straight leg in either order."""
    dx, dy = b[0]-a[0], b[1]-a[1]
    steps = min(abs(dx), abs(dy))
    if not steps:
        return
    if abs(dx) == abs(dy):
        yield [a, b]
        return
    x, y = (steps if dx > 0 else -steps), (steps if dy > 0 else -steps)
    yield [a, (a[0]+x, a[1]+y), b]
    yield [a, (b[0]-x, b[1]-y), b]


def _sites(points):
    # Doubled coordinates include the center of each diagonal unit square.
    # Opposite diagonals otherwise pass the lattice collision test.
    for a, b in zip(points, points[1:]):
        dx, dy = b[0]-a[0], b[1]-a[1]
        length = max(abs(dx), abs(dy))
        sx, sy = dx//length, dy//length
        for k in range(2*length):
            yield (2*a[0]+k*sx, 2*a[1]+k*sy)
    yield 2*points[-1][0], 2*points[-1][1]


class Occupancy:
    def __init__(self, body, pins, wires):
        self.fixed = {(2*x, 2*y) for x, y in body | set(pins)}
        self.used = Counter(site for wire in wires for site in _sites(wire["points"]))

    def connect(self, start, end):
        for path in alternatives(start, end):
            sites = list(_sites(path))
            if all(p not in self.fixed and not self.used[p] for p in sites[1:-1]):
                self.used.update(sites)
                return path
        return None


def _cut_corners(points, occupied):
    """Trim right angles, never converting an existing crossing into a bend."""
    result = [points[0]]
    for corner, b in zip(points[1:-1], points[2:]):
        a = result[-1]
        u = a[0]-corner[0], a[1]-corner[1]
        v = b[0]-corner[0], b[1]-corner[1]
        limit = min(max(map(abs, u)), max(map(abs, v)))
        if not limit or u[0]*u[1] or v[0]*v[1] or u[0]*v[0]+u[1]*v[1]:
            if a != corner:
                result.append(corner)
            continue
        # Bound work on long tracks and allow partial cuts only when they
        # save more than one grid step for the additional bend.
        for size in sorted({limit, min(limit, 8), min(limit, 4), min(limit, 2)}, reverse=True):
            left, right = [(corner[0]+size*((x>0)-(x<0)), corner[1]+size*((y>0)-(y<0)))
                           for x, y in (u, v)]
            if any(p not in (points[0], points[-1]) and occupied.used[2*p[0], 2*p[1]] > 1
                   for p in (left, right)):
                continue
            diagonal = list(_sites([left, right]))
            if any(p in occupied.fixed or occupied.used[p] for p in diagonal[1:-1]):
                continue
            occupied.used.update(diagonal[1:-1])
            if left != a:
                result.append(left)
            result.append(right)
            break
        else:
            result.append(corner)
    if result[-1] != points[-1]:
        result.append(points[-1])
    return result


def finish_failed(router):
    """Only commit a rescue if every missing point-to-point net fits."""
    missing = []
    for i in router.failed_nets:
        net = router.nets[i]
        if len(net.sinks) != 1 or router.net_paths.get(i):
            return None
        sink = net.sinks[0]
        a = router.footprints[i].output
        b = router.footprints[sink.node].inputs[sink.index]
        if a[0] == b[0] or a[1] == b[1]:
            return None
        missing.append((i, a, b))
    if not missing:
        return None
    wires = router.export_wires()
    occupied = Occupancy(router.body, router.pin_net, wires)
    for i, a, b in missing:
        points = occupied.connect(a, b)
        if not points:
            return None
        bits = router.g.nodes[i]["out_bits"]
        wires.append(dict(start=a, end=b, points=points, comment="",
                          color=4 if bits == 1 else 6 if bits == 32 else 2))
    return wires


@timed("refinement")
def shortcuts(graph, positions, wires, *, ignore_bodies=False):
    """Replace unbranched runs only. Preserve every pin and real junction."""
    pins, body = set(), set()
    for n in graph.nodes:
        shape = footprint(n["kind"], positions[n["id"]])
        body.update(auxiliary_pins(n["kind"], positions[n["id"]]) if ignore_bodies else shape.body)
        pins.update(shape.inputs)
        pins.update(shape.outputs)
    wires = cleanup_wires(wires, pins)
    occupied = Occupancy(body, pins, wires)
    incident = defaultdict(list)
    for i, wire in enumerate(wires):
        for p in (wire["start"], wire["end"]):
            incident[p].append(i)
    stops = {p for p, edges in incident.items() if p in pins or len(edges) != 2}
    seen = set()
    result = []
    for start in sorted(stops):
        checkpoint()
        for i in incident[start]:
            if i in seen:
                continue
            run = []
            original = [start]
            end = start
            while True:
                seen.add(i)
                w = wires[i]
                run.append(w)
                end = w["end"] if end == w["start"] else w["start"]
                original.append(end)
                if end in stops:
                    break
                first, second = incident[end]
                i = second if i == first else first
            if len(run) > 1 and start[0] != end[0] and start[1] != end[1]:
                sites = [p for w in run for p in _sites(w["points"])]
                occupied.used.subtract(sites)
                path = occupied.connect(start, end)
                if path:
                    result.append(dict(run[0], start=start, end=end, points=path))
                    continue
                occupied.used.update(sites)
            if len(run) > 1:
                path = _cut_corners(original, occupied)
                if path != original:
                    result.append(dict(run[0], start=start, end=end, points=path))
                    continue
            result.extend(run)
    result.extend(w for i, w in enumerate(wires) if i not in seen)
    return result
