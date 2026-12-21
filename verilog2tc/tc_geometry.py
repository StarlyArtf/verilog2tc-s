"""TC v16 board coordinates, pin geometry and conservative wire legality."""

from collections import defaultdict, deque
from dataclasses import dataclass

from .tc_binary import build_nets
from .tc_primitives import BODY_BOX, DECODER_PIN, DECODER_PINS, EXTRA_KEEPOUT, PIN_LAYOUT

Point = tuple[int, int]
MIN_COORD, MAX_COORD = -32768, 32767
IO_CELL_SIZE = 8
PROTECTED_BODIES = frozenset({"cc_input", "cc_output", "custom", "push_button",
                              "probe_wire_bit", "probe_wire_word"})


def external_slot(value: int) -> int:
    """TC get_custom_position (Steam build 27514765), signed div toward zero."""
    biased = value + 127
    return (biased + (7 if biased < 0 else 0)) // IO_CELL_SIZE - 15


def external_offset(anchor: Point) -> Point:
    return external_slot(anchor[0]), external_slot(anchor[1])


def slot_anchor(slot: int) -> int:
    """Keep three cells of routing slack on both sides of the pin anchor."""
    # Truncation widens slot -15 to [-134, -120].
    return slot * IO_CELL_SIZE - (10 if slot < -15 else 3)


def boundary_slot(value: int, sign: int) -> int:
    """Nearest slot whose anchor is at or beyond value in the given direction."""
    slot = external_slot(value)
    return slot + sign if sign * (slot_anchor(slot) - value) < 0 else slot


class GeometryError(AssertionError):
    """The board cannot safely be written to a TC v16 file."""


def check_point(point: Point) -> None:
    if not all(isinstance(v, int) and MIN_COORD <= v <= MAX_COORD for v in point):
        raise GeometryError(f"Coordinate outside TC v16 int16 range: {point}")


def transform(offset: Point, anchor: Point, rotation: int = 0) -> Point:
    x, y = offset
    if rotation not in (0, 1, 2, 3):
        raise GeometryError(f"Invalid TC rotation: {rotation}")
    dx, dy = ((x, y), (-y, x), (-x, -y), (y, -x))[rotation]
    point = anchor[0] + dx, anchor[1] + dy
    check_point(point)
    return point


@dataclass(frozen=True)
class Footprint:
    body: frozenset[Point]
    inputs: tuple[Point, ...]
    output: Point | None
    extra_outputs: tuple[Point, ...] = ()

    @property
    def outputs(self) -> tuple[Point, ...]:
        return (() if self.output is None else (self.output,)) + self.extra_outputs


def auxiliary_pins(kind: str, anchor: Point, rotation: int = 0) -> frozenset[Point]:
    """Electrical clearances survive even when ordinary body overlap is allowed."""
    return frozenset(transform(p, anchor, rotation) for p in EXTRA_KEEPOUT.get(kind, ()))


def footprint(kind: str, anchor: Point, rotation: int = 0) -> Footprint:
    check_point(anchor)
    if kind in {"ram", "load_port", "store_port"}:
        # Only user-wirable terminals are exposed. The socket occupies body cells.
        lo, hi, right, inputs, output = {
            "ram": (-8, 8, 14, (), None),
            "load_port": (-1, 0, 15, ((-15, -1), (-15, 0)), (16, -1)),
            "store_port": (-1, 1, 14, ((-15, -1), (-15, 0), (-15, 1)), None),
        }[kind]
        body = frozenset(transform((x, y), anchor, rotation)
                         for x in range(-14, right+1) for y in range(lo, hi+1))
        return Footprint(body, tuple(transform(p, anchor, rotation) for p in inputs),
                         transform(output, anchor, rotation) if output else None)
    if kind in {"push_button", "probe_wire_bit", "probe_wire_word"}:
        radius = 3 if kind == "probe_wire_word" else 2
        body = frozenset(transform((x, y), anchor, rotation)
                         for x in range(1-radius, radius) for y in range(-1, 2))
        if kind == "push_button":
            return Footprint(body, (), transform((radius, 0), anchor, rotation))
        return Footprint(body, (transform((-radius, 0), anchor, rotation),), None)
    if kind not in PIN_LAYOUT:
        raise GeometryError(f"No verified TC footprint for {kind}")
    if kind == DECODER_PIN:
        return Footprint(frozenset(), (), anchor)
    xmin, xmax, ymin, ymax = BODY_BOX[kind]
    body = {(x, y) for x in range(xmin, xmax + 1) for y in range(ymin, ymax + 1)}
    body.update(EXTRA_KEEPOUT.get(kind, ()))
    pins, out = PIN_LAYOUT[kind]
    return Footprint(
        frozenset(transform(p, anchor, rotation) for p in body),
        tuple(transform(p, anchor, rotation) for p in pins),
        None if kind in ("cc_output", "sram_bank", "sram_write") else transform(out, anchor, rotation),
        tuple(transform(p, anchor, rotation) for p in DECODER_PINS.get(kind, ())[1:]),
    )


def layout_footprint(kind: str, anchor: Point, rotation: int = 0) -> Footprint:
    shape = footprint(kind, anchor, rotation)
    if kind in DECODER_PINS:
        return Footprint(shape.body, shape.inputs, None)
    return shape


@dataclass
class BoardGeometry:
    bounds: tuple[int, int]
    footprints: list[Footprint]
    nets: list[dict]
    crossings: int
    length: int
    bends: int


def check_geometry(components: list[dict], wires: list[dict], *,
                   shapes: list[Footprint] | None = None, allow_diagonal=False,
                   ignore_bodies=False) -> BoardGeometry:
    """Check explicit end junctions and allow only clean interior crossings."""
    footprints = shapes if shapes is not None else [
        footprint(c["kind"], c["pos"], c.get("rot", 0)) for c in components
    ]
    if len(footprints) != len(components):
        raise GeometryError("Footprint count differs from component count")
    body: set[Point] = set()
    pins: set[Point] = set()
    io_cells: set[Point] = set()
    terminals: set[Point] = set()
    for component, item in zip(components, footprints):
        for point in (*item.body, *item.inputs, *item.outputs):
            check_point(point)
        reserved = (auxiliary_pins(component["kind"], component["pos"], component.get("rot", 0))
                    if ignore_bodies and component["kind"] not in PROTECTED_BODIES else item.body)
        overlap = body.intersection(reserved)
        if overlap:
            raise GeometryError(f"Component footprint/keepout collision at {min(overlap)}")
        body.update(reserved)
        if component["kind"] in PROTECTED_BODIES:
            terminals.update(item.inputs)
            terminals.update(item.outputs)
        if component["kind"] in ("cc_input", "cc_output"):
            x, y = component["pos"]
            cell = x // IO_CELL_SIZE, y // IO_CELL_SIZE
            if cell in io_cells:
                raise GeometryError(f"I/O 8×8 cell collision at {cell}")
            io_cells.add(cell)
    for item in footprints:
        for pin in (*item.inputs, *item.outputs):
            if pin in pins or pin in body:
                raise GeometryError(f"Pin collision at {pin}")
            pins.add(pin)

    for wire in wires:
        points = wire["points"]
        if len(points) < 2 or (wire["start"], wire["end"]) != (points[0], points[-1]):
            raise GeometryError("Invalid wire endpoints")
        for point in points:
            check_point(point)

    nets = build_nets(wires)
    horizontal: dict[Point, int] = {}
    vertical: dict[Point, int] = {}
    vertices: dict[Point, int] = {}
    # Each occupied edge is unique, including edges of the same net.
    horizontal_edges: set[Point] = set()
    vertical_edges: set[Point] = set()
    diagonal_cells = set()
    axial_interior = set()
    diagonal_interior = set()
    diagonal_centers = set()
    pin_rays = defaultdict(set)
    length = bends = 0
    for net_id, net in enumerate(nets):
        directions: dict[Point, set[int]] = {}
        for wire in net["wires"]:
            points = wire["points"]
            for point in points[1:-1]:
                if point in pins:
                    raise GeometryError(f"Wire passes a pin at {point} (intermediate vertex)")
            for point in points:
                if vertices.setdefault(point, net_id) != net_id:
                    raise GeometryError(f"Foreign endpoint or corner contact at {point}")
            for (x, y), (u, v) in zip(points, points[1:]):
                diagonal = x != u and y != v
                if (x, y) == (u, v) or (diagonal and (
                        not allow_diagonal or abs(u-x) != abs(v-y))):
                    raise GeometryError(f"Invalid wire direction or length at {(x, y)}")
                is_horizontal = y == v
                axis = horizontal if is_horizontal else vertical
                edges = horizontal_edges if is_horizontal else vertical_edges
                dx = (u > x) - (u < x)
                dy = (v > y) - (v < y)
                steps = max(abs(u-x), abs(v-y))
                length += steps
                direction = 2+int(dx == dy) if diagonal else int(is_horizontal)
                directions.setdefault((x, y), set()).add(direction)
                directions.setdefault((u, v), set()).add(direction)
                for k in range(steps + 1):
                    p = x + k * dx, y + k * dy
                    if p in body:
                        raise GeometryError(f"Wire enters component footprint at {p}")
                    if p in pins:
                        if 0 < k < steps:
                            raise GeometryError(f"Wire passes a pin at {p}")
                        # Splitting a straight run into two wire records must
                        # not disguise a through-route as two legal endpoints.
                        ray = (dx, dy) if k == 0 else (-dx, -dy)
                        if p in terminals and pin_rays[p]:
                            raise GeometryError(f"Wire uses I/O pin at {p} as a junction")
                        if (-ray[0], -ray[1]) in pin_rays[p]:
                            raise GeometryError(f"Wire passes a pin at {p} across two endpoints")
                        pin_rays[p].add(ray)
                    if diagonal:
                        if p in diagonal_interior or (0 < k < steps and p in diagonal_cells):
                            raise GeometryError(f"Diagonal contact at {p}")
                        diagonal_cells.add(p)
                        if 0 < k < steps:
                            diagonal_interior.add(p)
                        if k < steps:
                            center = (2*p[0]+dx, 2*p[1]+dy)
                            if center in diagonal_centers:
                                raise GeometryError(f"Diagonal overlap or half-grid crossing at {p}")
                            diagonal_centers.add(center)
                        continue
                    if allow_diagonal and 0 < k < steps:
                        axial_interior.add(p)
                    if axis.setdefault(p, net_id) != net_id:
                        raise GeometryError(f"Collinear contact between distinct nets at {p}")
                    if k < steps:
                        edge = p if dx + dy > 0 else (p[0] + dx, p[1] + dy)
                        if edge in edges:
                            raise GeometryError(f"Overlapping wire edges at {p}")
                        edges.add(edge)
        bends += sum(len(axes) >= 2 for axes in directions.values())

    if diagonal_cells.intersection(axial_interior):
        raise GeometryError("Diagonal touches interior of orthogonal segment")
    if diagonal_interior.intersection(horizontal) or diagonal_interior.intersection(vertical):
        raise GeometryError("Wire intersects interior of diagonal segment")

    for point, net_id in vertices.items():
        if horizontal.get(point, net_id) != net_id or vertical.get(point, net_id) != net_id:
            raise GeometryError(f"Unsplit T contact or corner crossing at {point}")

    all_points = [c["pos"] for c in components] + list(vertices)
    xs, ys = zip(*all_points) if all_points else ((0,), (0,))
    bounds = max(xs) - min(xs), max(ys) - min(ys)
    crossings = sum(horizontal[p] != vertical[p] for p in horizontal.keys() & vertical.keys())
    return BoardGeometry(bounds, footprints, nets, crossings, length, bends)


def cleanup_wires(wires: list[dict], pin_points: set[Point]) -> list[dict]:
    """Drop redundant leaves and join straight runs between explicit junctions."""
    cleaned = []
    for group in build_nets(wires):
        adjacency = defaultdict(set)
        for record in group["wires"]:
            for a, b in zip(record["points"], record["points"][1:]):
                if a != b:
                    adjacency[a].add(b)
                    adjacency[b].add(a)
        leaves = deque(p for p, neighbors in adjacency.items() if len(neighbors) == 1 and p not in pin_points)
        while leaves:
            point = leaves.popleft()
            if len(adjacency[point]) != 1:
                continue
            neighbor = adjacency.pop(point).pop()
            adjacency[neighbor].remove(point)
            if len(adjacency[neighbor]) == 1 and neighbor not in pin_points:
                leaves.append(neighbor)

        def stop(p):
            neighbors = adjacency[p]
            if p in pin_points or len(neighbors) != 2:
                return True
            a, b = neighbors
            return (a[0]-p[0])*(b[1]-p[1]) != (a[1]-p[1])*(b[0]-p[0])

        seen = set()
        original = group["wires"][0]
        for start in sorted(p for p in adjacency if stop(p)):
            for end in sorted(adjacency[start]):
                edge = tuple(sorted((start, end)))
                if edge in seen:
                    continue
                previous = start
                seen.add(edge)
                while not stop(end):
                    previous, end = end, next(p for p in adjacency[end] if p != previous)
                    seen.add(tuple(sorted((previous, end))))
                cleaned.append(dict(color=original["color"], comment=original.get("comment", ""),
                                    start=start, end=end, points=[start, end]))
    return cleaned
