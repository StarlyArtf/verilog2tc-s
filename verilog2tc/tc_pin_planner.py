"""Shared Foundry port placement for all flat layout engines."""
from heapq import heappop, heappush
from typing import NamedTuple

from .tc_pin_constraints import _open_sides, extended, new_slots, plan_slots, MIN_SLOT, MAX_SLOT
from .tc_geometry import external_offset, footprint, IO_CELL_SIZE, slot_anchor, boundary_slot
from .tc_workshop import LOW, HIGH


DIRECTIONS = {"cc_input": "input", "cc_output": "output"}


def _group(spec):
    return "fixed" if spec.get("mode") == "fixed" else spec["direction"]


def _shifted(pins, left, right):
    deltas = {"fixed": 0, "input": -left, "output": right}
    return {name: dict(spec, slot=[spec["slot"][0] + deltas[_group(spec)], spec["slot"][1]])
            for name, spec in pins.items()}


def movement_key(metrics):
    movement = metrics.get("pin_movement")
    if movement is None:
        return ()
    return movement["count"], movement["maximum"], movement["total"]


class PinPlacement(NamedTuple):
    offset: tuple[int, int]
    left: int
    right: int
    auto_pins: dict
    movement: dict
    deltas: dict | None = None

    def record(self, canvas):
        canvas.update(pin_movement=self.movement, pin_planning="before_routing")
        if self.deltas is not None:
            canvas["pin_deltas"] = self.deltas
        if self.auto_pins:
            canvas["auto_pins"] = self.auto_pins
        if self.left or self.right:
            canvas["pin_expansion"] = {"left": self.left, "right": self.right}


def _new_ports(ports, supplied):
    """Allocate stable rows before backend placement, leaving X to the core envelope."""
    used = {(s["direction"], s["slot"][1]) for s in supplied.values()}
    rows = range(MIN_SLOT, MAX_SLOT + 1)
    result = {}
    for node in ports:
        if node["id"] in supplied:
            continue
        side = DIRECTIONS[node["kind"]]
        free = [y for y in rows if (side, y) not in used]
        if not free:
            raise ValueError(f"No free {side} row for new pin {node['label']!r}")
        y = min(free, key=lambda y: (abs(y), y))
        used.add((side, y))
        result[node["id"]] = dict(direction=side, bits=node["bits"], slot=[0, y])
    return result


class PinPlan:
    """Materialize rows and outward column translations before routing.

    Backends use local coordinates. A frame records the rigid translation
    into the Foundry canvas. Export may translate the whole board only.
    """
    def __init__(self, graph, pins, *, preserve=False, public_ids=None):
        self.graph = graph
        ports = [n for n in graph.nodes if n["kind"] in DIRECTIONS
                 and (public_ids is None or n["id"] in public_ids)]
        self.supplied = {n["id"]: dict(pins[n["label"]]) for n in ports if n["label"] in pins}
        self.extended = extended(pins)
        self.preserve = preserve
        if self.extended:
            automatic = {}
            for n in ports:
                i = n["id"]
                if i not in self.supplied or self.supplied[i].get("mode") == "auto":
                    automatic[i] = self.supplied.pop(i, dict(direction=DIRECTIONS[n["kind"]],
                                                            bits=n["bits"], mode="auto"))
            self.new = new_slots(ports, self.supplied, automatic)
        else:
            self.new = _new_ports(ports, self.supplied)
        if preserve and not self.extended:
            for spec in self.supplied.values():
                spec["mode"] = "fixed"
            _open_sides({tuple(s["slot"]): i for i, s in self.supplied.items()})
        self.specs = {**self.supplied, **self.new}
        self.counts = {side: sum(_group(s) == side for s in self.supplied.values())
                       for side in ("input", "output")}
        # These are backend row hints, not the final shell coordinates.
        # Pulling the core toward a top/bottom edge grows it beyond the
        # locked interface on reimport. place_around uses the actual slots.
        self.rows = {i: 0 if spec.get("side") in ("top", "bottom") else slot_anchor(spec["slot"][1]) + 3
                     for i, spec in self.specs.items()}
        self.frames = {}

    def _key(self, positions):
        return tuple(positions[i] for i in self.specs)

    def frame(self, positions):
        try:
            return self.frames[self._key(positions)]
        except KeyError:
            raise AssertionError("Candidate moved a preplanned port") from None

    def _cost(self, dl, dr):
        a, b = self.counts["input"], self.counts["output"]
        return (a if dl else 0) + (b if dr else 0), max(dl, dr), a*dl + b*dr

    def _auto_slots(self, cx, left, right, proposed):
        if not self.new:
            return {}
        # Keep new ports outside the core and all existing ports on their side.
        edges = {"input": boundary_slot(left-cx, -1), "output": boundary_slot(right-cx, 1)}
        for spec in proposed.values():
            x = spec["slot"][0]
            edges["input"] = min(edges["input"], x - (spec["direction"] == "output"))
            edges["output"] = max(edges["output"], x + (spec["direction"] == "input"))
        return {i: dict(s, slot=[edges[s["direction"]], s["slot"][1]])
                for i, s in self.new.items()}

    def _origin(self, left, right, xs):
        """Choose a core translation and the minimum expansion needed at that origin."""
        cx = (left+right)//2
        # A fixed edge constrains the origin instead of moving with the core.
        low, high = -10**6, 10**6
        for spec in self.supplied.values():
            if _group(spec) != "fixed":
                continue
            x = slot_anchor(spec["slot"][0])
            if spec["direction"] == "input":
                high = min(high, left-x)
            else:
                low = max(low, right-x)
        # When the locked shell is tighter than the core, balance the
        # two edge violations relative to the actual port columns.
        cx = min(high, max(low, cx)) if low <= high else (low + high) // 2
        # Each elastic column can use three internal cells inside its slot.
        # Search only distinct expansion thresholds, never individual wire paths.
        unit = IO_CELL_SIZE
        inputs = [slot_anchor(s["slot"][0]) for s in self.supplied.values() if _group(s) == "input"]
        outputs = [slot_anchor(s["slot"][0]) for s in self.supplied.values() if _group(s) == "output"]

        limit_in = left-max(inputs, default=0)+3
        limit_out = right-min(outputs, default=0)-3

        def expansion(origin):
            dl = max(0, boundary_slot(max(inputs), 1) - boundary_slot(left + 3 - origin, -1)) if inputs else 0
            dr = max(0, boundary_slot(right - 3 - origin, 1) - boundary_slot(min(outputs), -1)) if outputs else 0
            return dl, dr

        dl = dr = 0
        if xs and (inputs or outputs):
            # The core itself must stay inside the translated canvas.
            lo, hi = max(low, max(xs)-HIGH), min(high, min(xs)-LOW)
            # Leave enough canvas for the outermost pin of each moving group.
            if inputs:
                hi = min(hi, limit_in + min(inputs) - LOW)
            if outputs:
                lo = max(lo, limit_out - (slot_anchor(MAX_SLOT) - max(outputs)))
            if lo <= hi:
                origins = {min(hi, max(lo, cx)), lo, hi}
                for threshold in ([limit_in] if inputs else []) + ([limit_out] if outputs else []):
                    origins.update(range(lo + (threshold-lo) % unit, hi+1, unit))
                cx = min(origins, key=lambda x: (self._cost(*expansion(x)), abs(x-cx), x))
            dl, dr = expansion(cx)
        return cx, dl, dr

    def _clear_slots(self, cx, left, right, dl, dr, occupied):
        # Mixed fixed and elastic columns may initially enclose one another.
        # Search slot translations only. No wires exist at this stage.
        queue = [(self._cost(dl, dr), dl, dr)]
        seen = set()
        mobile = {_group(s) for s in self.supplied.values()}
        while queue:
            _, dl, dr = heappop(queue)
            if (dl, dr) in seen:
                continue
            seen.add((dl, dr))
            proposed = _shifted(self.supplied, dl, dr)
            auto = self._auto_slots(cx, left, right, proposed)
            proposed.update(auto)
            slots = {tuple(s["slot"]): i for i, s in proposed.items()}
            if any(not MIN_SLOT <= x <= MAX_SLOT for x, _ in slots):
                continue
            if len(slots) == len(self.specs):
                try:
                    _open_sides(slots, occupied)
                except ValueError:
                    pass
                else:
                    return slots, auto, dl, dr
            if "input" in mobile:
                heappush(queue, (self._cost(dl+1, dr), dl+1, dr))
            if "output" in mobile:
                heappush(queue, (self._cost(dl, dr+1), dl, dr+1))
        raise AssertionError("No unobstructed horizontal pin placement within Foundry bounds")

    def place(self, positions, *, limits=None, y_origin=None, margin=7, rotations=None,
              row_adjust=None):
        """Use the core envelope or a backend's reserved channel edges."""
        points = []
        for i, pos in positions.items():
            if i not in self.specs:
                shape = footprint(self.graph.nodes[i]["kind"], pos, (rotations or {}).get(i, 0))
                points.extend((*shape.body, *shape.inputs, *shape.outputs))
        return self.place_around(positions, points, limits=limits, y_origin=y_origin,
                                 margin=margin, row_adjust=row_adjust)

    def place_around(self, positions, points, *, limits=None, y_origin=None, margin=7, row_adjust=None):
        """Plan public ports around already materialized native and custom footprints."""
        if points:
            xs, ys = zip(*points)
            left, right = min(xs)-margin, max(xs)+margin
            cy = (min(ys)+max(ys))//2
        else:
            xs = ys = ()
            left = right = cy = 0
        if limits is not None:
            left, right = limits
        if y_origin is not None:
            cy = y_origin + 3
        deltas = None
        if self.extended:
            # Use the actual core envelope. Left/right channel reservations
            # assume a two-sided interface and do not constrain other faces.
            bounds = dict(left=min(xs, default=0)-5, right=max(xs, default=0)+5,
                          top=min(ys, default=0)-5, bottom=max(ys, default=0)+5)
            (cx, cy), slots, auto, deltas, movement = plan_slots(
                self, points, ((left+right)//2, cy), bounds)
            dl = dr = 0
        else:
            cx, dl, dr = self._origin(left, right, xs)
            occupied = {external_offset((x-cx, y-cy)) for x, y in points}
            slots, auto, dl, dr = self._clear_slots(cx, left, right, dl, dr, occupied)
            count, maximum, total = self._cost(dl, dr)
            movement = dict(count=count, maximum=maximum, total=total)
        for (x, y), i in slots.items():
            px = cx+slot_anchor(x)
            if points and not self.extended:
                if self.specs[i]["direction"] == "input":
                    px = max(px-3, min(left, px))
                else:
                    px = min(px+3, max(right, px))
            positions[i] = (px, cy+slot_anchor(y)+(row_adjust or {}).get(i, 0))
        self.frames[self._key(positions)] = PinPlacement(
            (-cx, -cy), dl, dr, {self.graph.nodes[i]["label"]: s for i, s in auto.items()},
            movement, deltas)
        return positions
