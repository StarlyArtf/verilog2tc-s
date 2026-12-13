"""Row-stable Foundry pins with optional exact slot locks."""
import json
from itertools import chain
from pathlib import Path

from .tc_binary import parse_circuit_bytes
from .tc_geometry import footprint, IO_CELL_SIZE
from .tc_hierarchical_layout import external_offset
from .tc_validation import layout_components
from .tc_workshop import LOW, HIGH, check_canvas, dimensions

DIRECTIONS = {"cc_input": "input", "cc_output": "output"}


def pin_map(blob):
    board = parse_circuit_bytes(blob, legacy_fallback=False)
    if not board["custom_id"]:
        raise ValueError("Expected a Foundry custom component")
    pins = {}
    for c in board["components"]:
        if c["kind"] not in DIRECTIONS:
            continue
        name = c["user_label"]
        if not name or name in pins:
            raise ValueError(f"Missing or duplicate pin name {name!r}")
        pins[name] = dict(direction=DIRECTIONS[c["kind"]], bits=c["word_size"],
                          slot=list(external_offset(c["pos"])))
    return pins


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate pin map key {key!r}")
        result[key] = value
    return result


def _open_sides(slots, occupied=()):
    """A slot sees the outside iff it is an extreme point on its row or column."""
    rows, columns = {}, {}
    for x, y in set(slots).union(occupied):
        left, right = rows.get(y, (x, x))
        top, bottom = columns.get(x, (y, y))
        rows[y] = min(left, x), max(right, x)
        columns[x] = min(top, y), max(bottom, y)
    result = {}
    for (x, y), name in slots.items():
        left, right = rows[y]
        top, bottom = columns[x]
        sides = [side for side, clear in (
            ("left", x == left), ("right", x == right),
            ("up", y == top), ("down", y == bottom)) if clear]
        if not sides:
            raise ValueError(f"Pin {name!r} at exterior slot {(x, y)} blocked on all four sides")
        result[name] = sides
    return result


def check_pin_access(parts, shapes=None):
    """Check exterior grid rays against other ports and projected logic, never wires."""
    slots = {}
    occupied = set()
    for index, c in enumerate(parts):
        if c["kind"] in DIRECTIONS:
            slot = external_offset(c["pos"])
            if slot in slots:
                raise ValueError(f"{c['user_label']} and {slots[slot]} share exterior slot {slot}")
            slots[slot] = c["user_label"]
        else:
            shape = shapes[index] if shapes is not None else footprint(c["kind"], c["pos"], c["rot"])
            occupied.update(map(external_offset, shape.body))
            occupied.update(map(external_offset, shape.inputs))
            occupied.update(map(external_offset, shape.outputs))
    return _open_sides(slots, occupied)


def validate_pins(pins, graph=None):
    if not isinstance(pins, dict):
        raise ValueError("Expected a JSON object keyed by port name")
    slots = {}
    for name, spec in pins.items():
        if not isinstance(spec, dict) or spec.keys() - {"mode"} != {"direction", "bits", "slot"}:
            raise ValueError(f"{name}: expected direction, bits and slot")
        if spec.get("mode", "horizontal") not in ("horizontal", "fixed"):
            raise ValueError(f"{name}: pin mode must be horizontal or fixed")
        slot = spec["slot"]
        if (not isinstance(slot, list) or len(slot) != 2 or
                any(type(v) is not int or not LOW <= v * IO_CELL_SIZE <= HIGH for v in slot)):
            raise ValueError(f"{name}: invalid Foundry slot {slot}")
        if tuple(slot) in slots:
            raise ValueError(f"{name} and {slots[tuple(slot)]} share exterior slot {slot}")
        slots[tuple(slot)] = name
    # Pins moving together cannot resolve a blockage within their own group.
    for group in ("fixed", "input", "output"):
        _open_sides({slot: name for slot, name in slots.items()
                     if _group(pins[name]) == group})
    if graph is not None:
        expected = {n["label"]: (DIRECTIONS[n["kind"]], n["bits"])
                    for n in graph.nodes if n["kind"] in DIRECTIONS}
        if pins.keys() != expected.keys():
            raise ValueError(f"Pin map mismatch: missing {sorted(expected.keys()-pins.keys())}, "
                             f"unknown {sorted(pins.keys()-expected.keys())}")
        for name, (direction, bits) in expected.items():
            spec = pins[name]
            if type(spec["bits"]) is not int or (spec["direction"], spec["bits"]) != (direction, bits):
                raise ValueError(f"{name}: expected {direction} with {bits} bits")
    return pins


def load_pins(path, graph):
    path = Path(path)
    pins = (pin_map(path.read_bytes()) if path.suffix.lower() == ".data" else
            json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique))
    return validate_pins(pins, graph)


def _cells(c, pos):
    shape = footprint(c["kind"], pos, c["rot"])
    return shape.body | set(shape.inputs) | set(shape.outputs)


def _group(spec):
    return "fixed" if spec.get("mode") == "fixed" else spec["direction"]


def _extensions(pins, core):
    """Try the requested columns first, then outward translations by total distance."""
    yield 0, 0
    if all(_group(p) == "fixed" for p in pins.values()):
        return
    occupied = {external_offset(point) for c in core for point in _cells(c, c["pos"])}
    fixed = {tuple(p["slot"]): name for name, p in pins.items() if _group(p) == "fixed"}

    def distances(group, sign):
        moving = {name: p["slot"] for name, p in pins.items() if _group(p) == group}
        if not moving:
            return [0]
        edge = (LOW if sign < 0 else HIGH) // IO_CELL_SIZE
        limit = min(sign * (edge - x) for x, y in moving.values())
        # Scan from the requested column through the outer edge, plus a
        # spare slot for wire escape. Eliminate impossible sides independently.
        outer = max((sign * x for x, _ in occupied | fixed.keys()), default=0)
        clearance = max(0, outer - min(sign * x for x, _ in moving.values()) + 1)
        result = []
        for distance in range(min(limit, clearance + 1) + 1):
            shifted = {(x + sign * distance, y): name for name, (x, y) in moving.items()}
            if shifted.keys() & fixed.keys():
                continue
            try:
                _open_sides(fixed | shifted, occupied)
            except ValueError:
                continue
            result.append(distance)
        return result

    inputs = distances("input", -1)
    outputs = distances("output", 1)
    attempts = [(left, right) for left in inputs for right in outputs if left or right]
    yield from sorted(attempts, key=lambda pair: (sum(pair), max(pair), pair))


def _shifted(pins, left, right):
    deltas = {"fixed": 0, "input": -left, "output": right}
    return {name: dict(spec, slot=[spec["slot"][0] + deltas[_group(spec)], spec["slot"][1]])
            for name, spec in pins.items()}


def verify_slots(blob, requested, canvas):
    """Compare serialized slots with the exact accepted translations."""
    moves = canvas.get("pin_expansion", {})
    expected = _shifted(requested, moves.get("left", 0), moves.get("right", 0))
    for spec in expected.values():
        spec.pop("mode", None)
    if pin_map(blob) != expected:
        raise ValueError("Foundry pin map changed on readback")


def lock_slots(graph, pins, parts, wires, canvas, config, nets, pcl=None):
    """Expand elastic columns before resorting to moving the logic as a unit."""
    from .tc_workshop import bounds
    if all(list(external_offset(c["pos"])) == pins[c["user_label"]]["slot"]
           for c in parts if c["kind"] in DIRECTIONS):
        try:
            check_pin_access(parts)
        except ValueError:
            pass  # Slots match but their access rays need a different core position.
        else:
            return parts, wires, canvas
    core = [c for c in parts if c["kind"] not in DIRECTIONS]
    shifts = [(0, 0)]
    if core and pins:
        box = bounds(core, [])
        rows = [spec["slot"][1]*IO_CELL_SIZE for spec in pins.values()]
        # If a larger implementation fills the fixed outline, move its logic
        # clear of the ports as a group, preserving RAM and register geometry.
        cols = [spec["slot"][0]*IO_CELL_SIZE for spec in pins.values()]
        xs = (max(cols)+10-box[0], min(cols)-10-box[2])
        ys = (max(rows)+10-box[1], min(rows)-10-box[3])
        # A diagonal shift clears every port row and column simultaneously.
        shifts.extend((0, dy) for dy in ys)
        shifts.extend((dx, 0) for dx in xs)
        shifts.extend((dx, dy) for dx in xs for dy in ys)
    errors = []
    trials = chain(
        ((0, 0, left, right) for left, right in _extensions(pins, core)),
        ((dx, dy, 0, 0) for dx, dy in dict.fromkeys(shifts) if dx or dy),
    )
    for dx, dy, left, right in trials:
        proposed = _shifted(pins, left, right)
        trial = [dict(c, pos=(c["pos"][0]+dx, c["pos"][1]+dy))
                 if c["kind"] not in DIRECTIONS else dict(c) for c in parts]
        try:
            offset = canvas["offset"][0]+dx, canvas["offset"][1]+dy
            slots = {tuple(spec["slot"]): name for name, spec in proposed.items()}
            if len(slots) != len(pins):
                continue
            _open_sides(slots)
            result = _place(graph, proposed, trial, canvas, config, nets, pcl, offset)
        except (AssertionError, ValueError, RuntimeError) as error:
            errors.append(str(error))
            continue
        placed, routes, report = result
        if left or right:
            report["pin_expansion"] = {"left": left, "right": right}
        report["offset"] = offset
        return placed, routes, report
    raise ValueError("Pin placement failed: " + " / ".join(dict.fromkeys(errors)))


def _place(graph, pins, parts, canvas, config, nets, pcl, offset):
    from .tc_route import MazeRouter

    ports = [c for c in parts if c["kind"] in DIRECTIONS]
    used = set()
    for c in parts:
        if c["kind"] not in DIRECTIONS:
            used.update(_cells(c, c["pos"]))
    occupied = set()
    step = IO_CELL_SIZE
    half = step // 2
    offsets = sorted(((i, j) for i in range(-half, half) for j in range(-half, half)),
                     key=lambda p: (min(p) < 0, abs(p[0])+abs(p[1]), p))
    for c in ports:
        name = c["user_label"]
        x, y = pins[name]["slot"]
        for dx, dy in offsets:
            pos = x*step+dx, y*step+dy
            cell = pos[0]//step, pos[1]//step
            cells = _cells(c, pos)
            if (cell in occupied or cells & used or
                    any(not LOW <= v <= HIGH for point in cells for v in point)):
                continue
            c["pos"] = pos
            occupied.add(cell)
            used.update(cells)
            break
        else:
            raise ValueError(f"No free anchor for {name} at locked slot {(x,y)}")
    check_pin_access(parts)
    check_canvas(parts, [])
    logical = layout_components(graph, parts)
    router = MazeRouter(graph, {i: c["pos"] for i, c in enumerate(logical)},
                        rotations={i: c["rot"] for i, c in enumerate(logical)},
                        config=config, nets=nets)
    if pcl is not None:
        from .tc_pcl import route_locked
        ok = route_locked(router, pcl, offset)
    else:
        ok = router.route_all(min(3, config.routing.ripup_iterations), fanout_first=True)[0]
    if not ok:
        raise ValueError(f"Cannot route locked pins, failed nets {router.failed_nets}")
    wires = router.export_wires()
    box = check_canvas(parts, wires)
    width, height = dimensions(box)
    return parts, wires, dict(canvas, bounds=box, width=width, height=height, area=width*height)
