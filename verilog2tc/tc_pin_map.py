"""Row-stable Foundry pins with optional exact slot locks."""
import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .tc_binary import parse_circuit_bytes
from .tc_geometry import footprint, IO_CELL_SIZE
from .tc_hierarchical_layout import external_offset
from .tc_workshop import LOW, HIGH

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


def _group(spec):
    return "fixed" if spec.get("mode") == "fixed" else spec["direction"]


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


_active = ContextVar("foundry_pin_plan", default=None)


@contextmanager
def pin_planning(graph, pins):
    """One immutable interface per search, with independent frames per candidate."""
    token = _active.set(PinPlan(graph, pins) if pins else None)
    try:
        yield _active.get()
    finally:
        _active.reset(token)


def pin_plan(graph=None):
    plan = _active.get()
    return plan if graph is None or (plan and plan.graph is graph) else None


class PinPlan:
    """Materialize rows and outward column translations before routing.

    Backends use local coordinates. A frame records the rigid translation
    into the Foundry canvas. Export may translate the whole board only.
    """
    def __init__(self, graph, pins):
        self.graph = graph
        self.specs = {n["id"]: pins[n["label"]] for n in graph.nodes if n["kind"] in DIRECTIONS}
        self.rows = {i: spec["slot"][1]*IO_CELL_SIZE for i, spec in self.specs.items()}
        self.frames = {}

    def _key(self, positions):
        return tuple(positions[i] for i in self.specs)

    def frame(self, positions):
        try:
            return self.frames[self._key(positions)]
        except KeyError:
            raise AssertionError("Candidate moved a preplanned port") from None

    def place(self, positions, *, limits=None, y_origin=None, margin=7, rotations=None,
              row_adjust=None):
        """Use the core envelope or a backend's reserved channel edges."""
        points = []
        for i, pos in positions.items():
            if i not in self.specs:
                shape = footprint(self.graph.nodes[i]["kind"], pos, (rotations or {}).get(i, 0))
                points.extend((*shape.body, *shape.inputs, *shape.outputs))
        if points:
            xs, ys = zip(*points)
            left, right = min(xs)-margin, max(xs)+margin
            cy = (min(ys)+max(ys))//2
        else:
            left = right = cy = 0
        if limits is not None:
            left, right = limits
        if y_origin is not None:
            cy = y_origin
        cx = (left+right)//2
        # A fixed edge constrains the origin instead of moving with the core.
        low, high = -10**6, 10**6
        for spec in self.specs.values():
            if _group(spec) != "fixed":
                continue
            x = spec["slot"][0]*IO_CELL_SIZE
            if spec["direction"] == "input":
                high = min(high, left-x)
            else:
                low = max(low, right-x)
        if low <= high:
            cx = min(high, max(low, cx))
        moves = {"input": 0, "output": 0, "fixed": 0}
        for kind, sign, boundary in (("input", -1, left), ("output", 1, right)):
            required = max((sign*(boundary-cx)-sign*s["slot"][0]*IO_CELL_SIZE
                            for s in self.specs.values() if _group(s) == kind), default=0)
            if points:
                # Up to three cells outward are still inside the same exterior
                # slot. Use them before moving an entire public column.
                moves[kind] = max(0, (required-3+IO_CELL_SIZE-1)//IO_CELL_SIZE)
        # Mixed fixed and elastic columns may initially enclose one another.
        # Search slot translations only. No wires exist at this stage.
        from heapq import heappop, heappush
        queue = [(0, moves["input"], moves["output"])]
        seen = set()
        mobile = {_group(s) for s in self.specs.values()}
        occupied = {external_offset((x-cx, y-cy)) for x, y in points}
        while queue:
            cost, dl, dr = heappop(queue)
            if (dl, dr) in seen:
                continue
            seen.add((dl, dr))
            proposed = _shifted(self.specs, dl, dr)
            slots = {tuple(s["slot"]): i for i, s in proposed.items()}
            if any(not LOW <= x*IO_CELL_SIZE <= HIGH for x, _ in slots):
                continue
            if len(slots) == len(self.specs):
                try:
                    _open_sides(slots, occupied)
                except ValueError:
                    pass
                else:
                    break
            if "input" in mobile:
                heappush(queue, (cost+1, dl+1, dr))
            if "output" in mobile:
                heappush(queue, (cost+1, dl, dr+1))
        else:
            raise AssertionError("No unobstructed horizontal pin placement within Foundry bounds")
        for (x, y), i in slots.items():
            px = cx+x*IO_CELL_SIZE
            if points:
                if self.specs[i]["direction"] == "input":
                    px = max(px-3, min(left, px))
                else:
                    px = min(px+3, max(right, px))
            positions[i] = (px, cy+y*IO_CELL_SIZE+(row_adjust or {}).get(i, 0))
        self.frames[self._key(positions)] = ((-cx, -cy), dl, dr)
        return positions
