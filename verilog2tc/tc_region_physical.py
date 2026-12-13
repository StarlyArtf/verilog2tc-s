"""Single-level placement units, cross-region pin access and local routing trials."""

from collections import defaultdict
from statistics import median_low
from time import perf_counter

from .tc_geometry import layout_footprint
from .tc_layout_invariants import check_invariants, mandatory_failures, pin_escape
from .tc_search_budget import checkpoint, timed
from .tc_workshop import CANVASES, WorkshopError, require_size


def _grid_pitch(config, feedback):
    escape = max(4, 3 + config.layout.pin_clearance) + feedback
    step = 2 * escape + config.layout.layer_spacing + feedback - 1
    pitch = max(8, 4 + config.layout.component_spacing) + 2 * feedback
    return step, pitch


def grid_capacity(config, feedback=0):
    """Maximum counts before any track demand, measured between outer centers."""
    side = CANVASES[config.canvas_target][1]
    step, pitch = _grid_pitch(config, feedback)
    return (side - 1) // step + 1, (side - 1) // pitch + 1


def check_grid(slots, config, feedback=0):
    if not slots:
        return
    xs, ys = zip(*slots.values())
    step, pitch = _grid_pitch(config, feedback)
    try:
        require_size((0, 0, (max(xs)-min(xs))*step, (max(ys)-min(ys))*pitch),
                     target=config.canvas_target)
    except WorkshopError as error:
        raise WorkshopError(f"Channel grid lower bound before tracks: {error}") from error


def units(recognition):
    """Keep templates whole. An inferred region can span multiple such units."""
    from .tc_regions import selected_regions
    assigned = set()
    for item in selected_regions(recognition.root):
        assigned.update(item.nodes)
        yield item.id, item.kind, item.nodes
    for n, role in sorted(recognition.roles.items()):
        if n not in assigned:
            yield f"single:{n}", role, (n,)


def interface_bands(recognition, slots):
    """Aim boundary nets toward the row just outside the local pin group."""
    groups = list(units(recognition))
    owner = {n: key for key, _, members in groups for n in members}
    # Coalesce complete units, never split an existing template.
    for region in recognition.regions:
        members = set(region.members)
        for _, _, group in groups:
            if members.issuperset(group):
                owner.update(dict.fromkeys(group, region.id))
    rows = defaultdict(list)
    for n, (_, y) in slots.items():
        rows[owner[n]].append(y)
    limits = {key: (min(values), max(values)) for key, values in rows.items()}
    bands = {}
    for net in recognition.nets.values():
        if net.feedback or net.role in {"CLOCK", "RESET", "ENABLE", "CONTROL"}:
            continue
        source = owner[net.id]
        targets = [pin for pin in net.sinks if pin.role == "DATA" and owner[pin.node] != source]
        if not targets:
            continue
        lo, hi = limits[source]
        y = median_low(sorted(slots[p.node][1] for p in targets))
        if y < lo:
            band = lo
        elif y > hi:
            band = hi + 1
        else:
            band = slots[net.id][1] + int(y >= slots[net.id][1])
        bands[net.id] = band
    return bands


def physical_report(recognition, components):
    """Real v16 device and terminal extents. Sparse regions may interleave."""
    shapes = [layout_footprint(c["kind"], c["pos"], c["rot"]) for c in components]
    def describe(key, kind, nodes):
        cells = set()
        for n in nodes:
            shape = shapes[n]
            cells.update(shape.body, shape.inputs, shape.outputs)
            cells.add(components[n]["pos"])
        xs, ys = zip(*cells)
        return dict(id=key, kind=kind, nodes=nodes, occupied_cells=len(cells),
                    bounds=(min(xs), min(ys), max(xs), max(ys)), terminals=[])

    records = [describe(*group) for group in units(recognition)]
    composites = [describe(r.id, r.kind, r.members) for r in recognition.regions]
    for groups in (records, composites):
        owners = {n: g for g in groups for n in g["nodes"]}
        for net in recognition.nets.values():
            driver = owners.get(net.id)
            for pin in net.sinks:
                sink = owners.get(pin.node)
                if driver is sink:
                    continue
                link = dict(net=net.id, sink=pin.node, index=pin.index,
                            width=net.width, role=pin.role)
                if driver is not None:
                    driver["terminals"].append(dict(link, direction="out", point=shapes[net.id].output))
                if sink is not None:
                    sink["terminals"].append(dict(link, direction="in", point=shapes[pin.node].inputs[pin.index]))
    return dict(units=records, composites=composites)


def _trial_moves(graph, recognition, base, config, rotations=None):
    """Rank translations by estimated reduction in external pin distance."""
    from .tc_regions import RIGID
    positions = base.positions
    rotations = rotations or getattr(base, "rotations", {})
    protected = {n for bits in recognition.logical_buses.values() for _, n in bits}
    protected.update(n for bits in base.trace.get("bus_groups", {}).values() for _, n in bits)
    incidence = defaultdict(set)
    for net in recognition.nets.values():
        incidence[net.id].add(net.id)
        if net.feedback or net.role in {"CLOCK", "RESET"} or net.high_fanout:
            protected.add(net.id)
        for pin in net.sinks:
            incidence[pin.node].add(net.id)
    shapes = [
        layout_footprint(
            n["kind"], positions[n["id"]], rotations.get(n["id"], 0),
        )
        for n in graph.nodes
    ]
    radius = config.placement.local_search_radius
    if base.name.startswith("regional-standard"):
        from .tc_config_resolver import ConfigResolver
        radius = min(radius, ConfigResolver.resolve(mode="auto").config.placement.local_search_radius)
    groups = list(units(recognition))
    occupied = {p: n for n, shape in enumerate(shapes)
                for p in (*shape.body, *shape.inputs, *shape.outputs)}
    # Frozen tracks are obstacles as well, even between two bend vertices.
    horizontal = defaultdict(list)
    vertical = defaultdict(list)
    for wire in base.circuit["wires"]:
        points = wire["points"]
        for (x, y), (u, v) in zip(points, points[1:]):
            if x == u:
                vertical[x].append((min(y, v), max(y, v), wire["net_id"]))
            else:
                horizontal[y].append((min(x, u), max(x, u), wire["net_id"]))

    def blocked(x, y, affected):
        return (any(lo <= x <= hi and n not in affected for lo, hi, n in horizontal[y])
                or any(lo <= y <= hi and n not in affected for lo, hi, n in vertical[x]))

    candidates = []
    for key, kind, nodes in groups:
        if kind in RIGID or kind in {"io", "feedback"}:
            continue
        members = set(nodes)
        affected = set().union(*(incidence[n] for n in nodes))
        if not affected or affected & protected:
            continue
        vectors = []
        for net in sorted(affected):
            a = shapes[net].output
            for pin in recognition.nets[net].sinks:
                if (net in members) == (pin.node in members):
                    continue
                b = shapes[pin.node].inputs[pin.index]
                sign = 1 if net in members else -1
                vectors.append(((b[0]-a[0])*sign, (b[1]-a[1])*sign))
        if not vectors:
            continue
        checkpoint()
        load = sum(len(recognition.nets[n].sinks) for n in affected)
        before = sum(abs(x)+abs(y) for x, y in vectors)
        offsets = set()
        for axis in (0, 1):
            offset = median_low([v[axis] for v in vectors])
            distance = min(abs(offset), radius)
            for step in (1, distance//2, distance):
                shift = step if offset > 0 else -step
                offsets.add((shift, 0) if axis == 0 else (0, shift))
        # Close an access gap without placing two physical pins on one cell.
        for x, y in vectors:
            offsets.update(((x-1, y), (x+1, y)))
        access = {
            n: pin_escape(
                graph.nodes[n]["kind"], shapes[n], rotations.get(n, 0),
            )
            for n in nodes
        }
        for dx, dy in offsets:
            if not 0 < abs(dx)+abs(dy) <= radius:
                continue
            after = sum(abs(x-dx)+abs(y-dy) for x, y in vectors)
            if after >= before:
                continue
            if any(occupied.get((x+dx, y+dy), n) not in members or blocked(x+dx, y+dy, affected)
                   for n in nodes for x, y in (*shapes[n].body, *shapes[n].inputs, *shapes[n].outputs)):
                continue
            # Favor short, routable repairs over a small change to a long trunk.
            blocked_access = sum(occupied.get((x+dx, y+dy), n) not in members
                                 or blocked(x+dx, y+dy, affected)
                                 for n in nodes for x, y in access[n])
            benefit = (before-after) / ((1+blocked_access) * load * (1+after))
            candidates.append((-benefit, key, dx, dy, nodes, tuple(sorted(affected))))
    return sorted(candidates)


def reroute_unit(graph, recognition, base, config, move, remaining):
    """An isolated transaction. Only incident nets are torn up, including all fanouts."""
    from .tc_route import MazeRouter
    _, _, dx, dy, nodes, affected = move
    positions = base.positions.copy()
    for n in nodes:
        x, y = positions[n]
        positions[n] = x+dx, y+dy
    if mandatory_failures(check_invariants(graph, recognition, positions)):
        raise ValueError("mandatory region geometry")
    router = MazeRouter(graph, positions, config=config, nets=recognition.nets)
    router.expansion_limit = remaining[0]
    frozen = [w for w in base.circuit["wires"] if w["net_id"] not in affected]
    for wire in frozen:
        router._commit_vertices(wire["net_id"], wire["points"])
    try:
        for net in affected:
            checkpoint()
            targets = [router.footprints[p.node].inputs[p.index] for p in recognition.nets[net].sinks]
            if not router._route_net(net, router.footprints[net].output, targets):
                raise ValueError(f"unroutable incident net {net}")
    finally:
        remaining[0] -= router.search_expansions
    wires = frozen + [dict(w, net_id=n) for n in affected for w in router.export_wires((n,))]
    return positions, wires


@timed("refinement")
def refine_units(graph, recognition, config, base, evaluate, candidates, history):
    """Commit validated improvements only. A timeout leaves earlier snapshots eligible."""
    iterations = config.optimization.local_refinement_iterations
    limit = min(iterations, {"fast": 0, "normal": 2, "thorough": 5}[config.effort])
    budget = [max(0, config.optimization.routing_search_budget -
                  base.trace["regional"].get("maze_expansions", 0))]
    tried = set()
    visited = set()
    moves = None
    for _ in range(limit):
        checkpoint()
        # A depleted A* budget still permits the router’s bounded direct paths.
        if moves is None:
            moves = _trial_moves(graph, recognition, base, config)
        move = next((m for m in moves if m[1] not in visited), None)
        if move is None:
            move = next((m for m in moves if m[1:4] not in tried), None)
        if not move:
            break
        _, key, dx, dy, nodes, affected = move
        tried.add(move[1:4])
        visited.add(key)
        record = dict(unit=key, nodes=nodes, shift=(dx, dy), affected=affected,
                      base=base.name, accepted=False)
        history.append(record)
        begin = perf_counter()
        try:
            positions, wires = reroute_unit(graph, recognition, base, config, move, budget)
            trace = dict(base.trace)
            trace["global_routes"] = {**trace["global_routes"],
                                      **{n: {"unit_reroute": True, "local_maze": True} for n in affected}}
            regional = trace["regional"]
            trace["regional"] = dict(regional,
                                     channel_shortcuts=sorted(set(regional.get("channel_shortcuts", ())) - set(affected)),
                                     local_moves=[*regional.get("local_moves", []), record])
            trial = evaluate(f"{base.name}+move", positions, wires, trace, perf_counter()-begin)
            record["score"] = trial.score
            if trial.score >= base.score:
                record["reason"] = "no score improvement"
                continue
            record["accepted"] = True
            candidates.append(trial)
            base = trial
            moves = None
        except (AssertionError, RuntimeError, ValueError) as error:
            record["reason"] = str(error)
        except TimeoutError as error:
            record["reason"] = str(error)
            raise
        finally:
            record["remaining_expansions"] = budget[0]

