"""Physical pin constraints in exterior Foundry slots."""
from collections import defaultdict
from heapq import heappop, heappush

from .tc_geometry import IO_CELL_SIZE, external_offset, slot_anchor, boundary_slot
from .tc_workshop import LOW, HIGH

MODES = ("fixed", "horizontal", "vertical", "edge", "flexible", "auto")
OPTIONS = ("mode", "side", "group", "max_move")
VECTORS = {"left": (-1, 0), "right": (1, 0), "top": (0, -1), "bottom": (0, 1)}
RAYS = {"top": "up", "bottom": "down", "left": "left", "right": "right"}
MIN_SLOT, MAX_SLOT = boundary_slot(LOW, 1), boundary_slot(HIGH, -1)


class BlockedPin(ValueError):
    def __init__(self, name, message):
        self.name = name
        super().__init__(message)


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
            raise BlockedPin(name, f"Pin {name!r} at exterior slot {(x, y)} blocked on all four sides")
        result[name] = sides
    return result


def extended(pins):
    return any(s.get("mode") not in (None, "horizontal", "fixed") or
               any(k in s for k in ("side", "group", "max_move")) for s in pins.values())


def side_of(s):
    if "side" in s:
        return s["side"]
    if s.get("mode", "horizontal") in ("horizontal", "auto"):
        return "left" if s["direction"] == "input" else "right"


def group_key(name, s):
    mode = s.get("mode", "horizontal")
    if "group" in s:
        return "named", s["group"]
    if mode in ("horizontal", "vertical"):
        return mode, side_of(s)
    return "single", name


def check_options(name, s, groups):
    mode = s.get("mode", "horizontal")
    side = side_of(s)
    if mode not in MODES or ("side" in s and (not isinstance(side, str) or side not in VECTORS)):
        raise ValueError(f"{name}: invalid pin mode or side")
    if mode == "horizontal" and side not in ("left", "right"):
        raise ValueError(f"{name}: horizontal requires left or right")
    if mode == "vertical" and side not in ("top", "bottom"):
        raise ValueError(f"{name}: vertical requires top or bottom")
    if mode == "edge" and not side:
        raise ValueError(f"{name}: edge requires a side")
    if "max_move" in s and (type(s["max_move"]) is not int or s["max_move"] < 0):
        raise ValueError(f"{name}: max_move must be a nonnegative integer")
    if mode == "auto" and ("group" in s or "max_move" in s):
        raise ValueError(f"{name}: auto pins cannot have group or max_move")
    if "group" in s:
        key = s["group"]
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{name}: group must be a nonempty string")
        if groups.setdefault(key, (mode, side)) != (mode, side):
            raise ValueError(f"{name}: group {key!r} must share mode and physical side")


def legal_delta(s, delta):
    dx, dy = delta
    distance = abs(dx) + abs(dy)
    if distance > s.get("max_move", distance):
        return False
    mode = s.get("mode", "horizontal")
    if mode == "fixed":
        return distance == 0
    if mode in ("horizontal", "vertical", "edge"):
        vx, vy = VECTORS[side_of(s)]
        outward = vx*dx + vy*dy
        return outward >= 0 if mode == "edge" else outward == distance
    return True


def new_slots(ports, supplied, automatic):
    """Reserve one row or column on the requested side for each new pin."""
    used = defaultdict(set)
    for s in supplied.values():
        side = side_of(s) or ("left" if s["direction"] == "input" else "right")
        used[side].add(s["slot"][int(side in ("left", "right"))])
    result = {}
    for node in ports:
        i = node["id"]
        if i in supplied:
            continue
        s = automatic[i]
        side = side_of(s)
        free = (v for v in range(MIN_SLOT, MAX_SLOT+1) if v not in used[side])
        value = min(free, key=lambda v: (abs(v), v), default=None)
        if value is None:
            raise ValueError(f"No space on {side} for {node['label']}")
        used[side].add(value)
        slot = [0, value] if side in ("left", "right") else [value, 0]
        result[i] = dict(s, slot=slot)
    return result


def _axis_origin(center, bounds, members, supplied, axis):
    """Fit opposite faces together, respecting the tightest limit of each group."""
    # A group needs a shift whenever the origin passes its innermost member.
    # Only transitions between slot distances can improve the movement score.
    constraints = []
    lo, hi = None, None
    for ids in members:
        spec = supplied[ids[0]]
        side = side_of(spec)
        if not side or not VECTORS[side][axis]:
            continue
        sign = VECTORS[side][axis]
        inner = min(sign*supplied[i]["slot"][axis] for i in ids)
        threshold = bounds[side] - slot_anchor(sign*inner)
        room = min(MAX_SLOT-x if sign > 0 else x-MIN_SLOT
                   for x in (supplied[i]["slot"][axis] for i in ids))
        limit = min([room] + [supplied[i].get("max_move", room) for i in ids])
        if spec.get("mode") == "fixed":
            limit = 0
        bound = bounds[side] - slot_anchor(sign*(inner+limit))
        if sign > 0:
            lo = bound if lo is None else max(lo, bound)
        else:
            hi = bound if hi is None else min(hi, bound)
        constraints.append((sign, threshold, len(ids), inner))
    if not constraints:
        return center
    cuts = [t for _, t, _, _ in constraints]
    lo = min(center, *cuts) if lo is None else lo
    hi = max(center, *cuts) if hi is None else hi
    if lo > hi:
        raise AssertionError("Opposite pin sides cannot fit within max_move limits")
    choices = {lo, hi, max(lo, min(center, hi))}
    for remainder in {t % IO_CELL_SIZE for t in cuts}:
        choices.update(range(lo + (remainder-lo) % IO_CELL_SIZE, hi+1, IO_CELL_SIZE))

    def score(origin):
        count = maximum = total = 0
        for sign, threshold, size, inner in constraints:
            distance = sign*(threshold-origin)
            if distance > 0:
                edge = boundary_slot(threshold + slot_anchor(sign * inner) - origin, sign)
                move = sign * edge - inner
                count += size
                maximum = max(maximum, move)
                total += size*move
        return count, maximum, total, abs(origin-center), origin

    return min(choices, key=score)


def _check_sides(slots, occupied, specs):
    access = _open_sides(slots, occupied)
    for i, rays in access.items():
        side = side_of(specs[i])
        if side and RAYS[side] not in rays:
            raise BlockedPin(i, f"Pin {i} blocked on {side} side")


def _auto_positions(plan, slots, edges, occupied):
    """Extend a legal interface without closing any existing port's last ray."""
    result = {}
    for i, s in plan.new.items():
        side = side_of(s)
        axis = int(side in ("top", "bottom"))
        sign = VECTORS[side][axis]
        start = edges[side]
        preferred = s["slot"][1-axis]
        tangents = sorted(range(MIN_SLOT, MAX_SLOT+1), key=lambda t: (abs(t-preferred), t))
        # Try the nearest row/column first. A second column clears corner collisions.
        for normal in (start, start+sign):
            if not MIN_SLOT <= normal <= MAX_SLOT:
                continue
            for t in tangents:
                pos = (t, normal) if axis else (normal, t)
                if pos in slots or pos in occupied:
                    continue
                slots[pos] = i
                try:
                    _check_sides(slots, occupied, plan.specs)
                except ValueError:
                    del slots[pos]
                    continue
                result[i] = dict(direction=s["direction"], bits=s["bits"], slot=list(pos))
                break
            if i in result:
                break
        else:
            raise ValueError(f"No unobstructed auto slot on {side}")
    return result


def plan_slots(plan, points, origin, bounds):
    """Best-first search over rigid translations, branching on blocked groups."""
    supplied = plan.supplied
    groups = defaultdict(list)
    for i, s in supplied.items():
        groups[group_key(i, s)].append(i)
    members = list(groups.values())
    owner = {i: k for k, ids in enumerate(members) for i in ids}
    cx, cy = (_axis_origin(v, bounds, members, supplied, axis) for axis, v in enumerate(origin))
    edges = {}
    for side, vector in VECTORS.items():
        axis = int(side in ("top", "bottom"))
        sign = vector[axis]
        edges[side] = boundary_slot(bounds[side]-(cx, cy)[axis], sign)
    occupied = {external_offset((x-cx, y-cy)) for x, y in points}

    initial = []
    for ids in members:
        side = side_of(supplied[ids[0]])
        dx = dy = 0
        if side:
            vx, vy = VECTORS[side]
            axis = int(bool(vy))
            need = max([0]+[(vx+vy)*(edges[side]-supplied[i]["slot"][axis]) for i in ids])
            dx, dy = vx*need, vy*need
        initial.append((dx, dy))

    queue, seen = [], set()
    limits = []
    for ids in members:
        xs, ys = zip(*(supplied[i]["slot"] for i in ids))
        limits.append((MIN_SLOT-min(xs), MAX_SLOT-max(xs), MIN_SLOT-min(ys), MAX_SLOT-max(ys)))

    def enqueue(state):
        if state in seen:
            return
        seen.add(state)
        for ids, delta, (x0, x1, y0, y1) in zip(members, state, limits):
            if not (x0 <= delta[0] <= x1 and y0 <= delta[1] <= y1):
                return
            if any(not legal_delta(supplied[i], delta) for i in ids):
                return
        ds = [abs(x)+abs(y) for x, y in state]
        count = sum(len(ids) for ids, d in zip(members, ds) if d)
        total = sum(len(ids)*d for ids, d in zip(members, ds))
        heappush(queue, ((count, max(ds, default=0), total), state))

    if not plan.preserve or not any(dx or dy for dx, dy in initial):
        enqueue(tuple(initial))
    for _ in range(4096):
        if not queue:
            break
        cost, state = heappop(queue)
        slots, conflicts = {}, set()
        for i, s in supplied.items():
            k = owner[i]
            x, y = (a+b for a, b in zip(s["slot"], state[k]))
            side = side_of(s)
            if not (MIN_SLOT <= x <= MAX_SLOT and MIN_SLOT <= y <= MAX_SLOT):
                conflicts.add(k)
            if side:
                vx, vy = VECTORS[side]
                if vx*x + vy*y < (vx+vy)*edges[side]:
                    conflicts.add(k)
            if (x, y) in slots:
                conflicts.update((k, owner[slots[x, y]]))
            if (x, y) in occupied:
                conflicts.add(k)
            slots[x, y] = i
        if not conflicts:
            try:
                _check_sides(slots, occupied, supplied)
                auto = _auto_positions(plan, slots, edges, occupied)
            except BlockedPin as blocked:
                # Only the pin itself or another pin sharing its row/column
                # can clear the ray. Avoid expanding unrelated groups.
                x0, y0 = next(pos for pos, i in slots.items() if i == blocked.name)
                conflicts.update(owner[i] for (x, y), i in slots.items()
                                 if i in owner and (x == x0 or y == y0))
            except ValueError:
                conflicts.update(range(len(members)))
            else:
                deltas = {plan.graph.nodes[i]["label"]: list(state[owner[i]]) for i in supplied}
                return (cx, cy), slots, auto, deltas, dict(zip(("count", "maximum", "total"), cost))
        if not plan.preserve:
            for k in sorted(conflicts):
                dx, dy = state[k]
                for vx, vy in VECTORS.values():
                    delta = dx+vx, dy+vy
                    if abs(delta[0])+abs(delta[1]) <= abs(dx)+abs(dy):
                        continue
                    if all(legal_delta(supplied[i], delta) for i in members[k]):
                        enqueue(state[:k]+(delta,)+state[k+1:])
    raise AssertionError("No legal pin placement found within side, group and max_move constraints")
