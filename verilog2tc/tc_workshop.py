"""Export canvas policies. The v16 file format itself admits larger coordinates."""

from itertools import product

from .tc_geometry import IO_CELL_SIZE, external_offset, footprint

SIDE = 128 * IO_CELL_SIZE
LOW = -(SIDE // 2)
HIGH = LOW + SIDE - 1
CANVASES = {"foundry": ("Workshop", SIDE), "architecture": ("Architecture", 255 * IO_CELL_SIZE)}


class WorkshopError(RuntimeError):
    pass


def bounds(components, wires, *, shapes=None):
    """Inclusive. Wire segments are orthogonal, so vertices cover all extrema."""
    if shapes is None:
        shapes = (footprint(c["kind"], c["pos"], c.get("rot", 0)) for c in components)
    points = [c["pos"] for c in components]
    for shape in shapes:
        points.extend(shape.body)
        points.extend(shape.inputs)
        points.extend(shape.outputs)
    for wire in wires:
        points.extend(wire["points"])
    if not points:
        raise WorkshopError("Empty workshop layout")
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def dimensions(box):
    return box[2]-box[0]+1, box[3]-box[1]+1


def require_size(box, *, target="foundry"):
    label, side = CANVASES[target]
    w, h = dimensions(box)
    if max(w, h) > side:
        raise WorkshopError(
            f"{label} {side}x{side}: occupied {w}x{h}, "
            f"overflow x={max(0,w-side)}, y={max(0,h-side)} wiring cells"
        )


def check_canvas(components, wires, *, shapes=None, target="foundry"):
    label, side = CANVASES[target]
    low, high = -side//2, side//2-1
    box = bounds(components, wires, shapes=shapes)
    require_size(box, target=target)
    if min(box[:2]) < low or max(box[2:]) > high:
        raise WorkshopError(
            f"{label} [{low},{high}]: bounds {box}, "
            f"overflow x={max(0,low-box[0],box[2]-high)}, y={max(0,low-box[1],box[3]-high)}"
        )
    return box


def center_offset(components, box, *, preserve_phase=False, target="foundry", shapes=None):
    """Search near the center, deduplicating periodic I/O grid phases."""
    require_size(box, target=target)
    label, side = CANVASES[target]
    low, high = -side//2, side//2-1
    ports = [c["pos"] for c in components if c["kind"] in {"cc_input", "cc_output"}]

    def offsets(lo, hi):
        ideal = (low + high - lo - hi) // 2
        return range(max(low-lo, ideal-IO_CELL_SIZE+1), min(high-hi, ideal+IO_CELL_SIZE)+1)

    def rank(delta):
        residual = [abs(box[i]+box[i+2]+2*delta[i]-low-high) for i in range(2)]
        # Retain the original track phase only for equally central solutions.
        shifted = preserve_phase and any(v % IO_CELL_SIZE for v in delta)
        return sum(r*r for r in residual), shifted, delta

    from .tc_pin_constraints import BlockedPin
    from .tc_pin_map import check_pin_access

    blocked = None
    seen = set()
    for dx, dy in sorted(product(offsets(box[0],box[2]), offsets(box[1],box[3])), key=rank):
        # Signed division breaks eight-cell periodicity at -127.
        phase = ((dx, dy) if min(box[0]+dx, box[1]+dy) < -127 else
                 (dx % IO_CELL_SIZE, dy % IO_CELL_SIZE, None))
        if phase in seen:
            continue
        seen.add(phase)
        moved = [(x + dx, y + dy) for x, y in ports]
        if len({(x // IO_CELL_SIZE, y // IO_CELL_SIZE) for x, y in moved}) != len(ports):
            continue
        if ports and target == "foundry":
            # Exterior slots use the engine projection, internal cells use floor.
            if len(set(map(external_offset, moved))) != len(ports):
                continue
            if shapes is not None:
                try:
                    check_pin_access(components, shapes, offset=(dx, dy))
                except BlockedPin as error:
                    blocked = error
                    continue
        return dx, dy
    if blocked is not None:
        raise blocked
    raise WorkshopError(f"{label} {side}x{side}: no legal I/O grid offset for bounds {box}")


def center(components, wires, *, shapes=None, preserve_phase=False, target="foundry", offset=None):
    shapes = (list(shapes) if shapes is not None else
              [footprint(c["kind"], c["pos"], c.get("rot", 0)) for c in components])
    box = bounds(components, wires, shapes=shapes)
    _, side = CANVASES[target]
    low, high = -side//2, side//2-1
    dx, dy = offset if offset is not None else center_offset(
        components, box, preserve_phase=preserve_phase, target=target, shapes=shapes)

    def move(point):
        return point[0]+dx, point[1]+dy

    parts = [{**c, "pos": move(c["pos"])} for c in components]
    routes = []
    for wire in wires:
        points = [move(p) for p in wire["points"]]
        routes.append({**wire, "points": points, "start": points[0], "end": points[-1]})
    w, h = dimensions(box)
    report = dict(target=target, side=side, limits=(low, high), offset=(dx,dy), width=w, height=h,
                  area=w*h, bounds=(*move(box[:2]), *move(box[2:])))
    report["center_error"] = tuple((a + b - low - high) / 2 for a, b in
                                   zip(report["bounds"][:2], report["bounds"][2:]))
    return parts, routes, report


def translate_guides(trace, offset):
    """Keep physical routing guides in the serialized board's coordinate frame."""
    dx, dy = offset

    def point(p):
        return p[0]+dx, p[1]+dy

    def box(b):
        return (*point(b[:2]), *point(b[2:]))

    if pcl := trace.get("pcl"):
        from .tc_pcl import shifted_guides
        pcl["trunk_guides"] = {
            t.net: (t.kind, t.vertical, t.coordinate, t.start, t.end)
            for t in shifted_guides(pcl, offset)
        }
    if schematic := trace.get("schematic"):
        schematic["regions"] = {name: box(b) for name, b in schematic["regions"].items()}
        schematic["internal_bounds"] = box(schematic["internal_bounds"])
        for track in schematic["tracks"]:
            for key in ("start", "end"):
                track[key] = point(track[key])
            if track.get("actual"):
                track["actual"] = [point(p) for p in track["actual"]]
    for channel in trace.get("channels", []):
        vertical = channel["direction"] == "vertical"
        channel["origin"] += dx if vertical else dy
        if vertical:
            channel["tracks"] = [[(lo+dy,hi+dy) for lo,hi in lane] for lane in channel["tracks"]]
    for route in trace.get("global_routes", {}).values():
        if "y" in route:
            route["y"] += dy
    topology = trace.get("topology", {})
    for plan in topology.get("planned_skeletons", {}).values():
        plan["lane"] += dx if plan["vertical"] else dy
        for key in ("start", "end"):
            plan[key] += dy if plan["vertical"] else dx
        for tap in plan["taps"]:
            tap["point"] = point(tap["point"])
    for net in topology.get("skeletons", {}).values():
        for key in ("trunk", "connected_pins", "junctions", "access_points"):
            if net.get(key):
                net[key] = [point(p) for p in net[key]]
        net["branches"] = [[point(p) for p in segment] for segment in net["branches"]]
        if net["bounds"]:
            net["bounds"] = box(net["bounds"])
    for decision in topology.get("decisions", []):
        if "position" in decision:
            decision["position"] = point(decision["position"])

