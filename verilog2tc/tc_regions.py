"""Local placement decisions on one shared slot grid and electrical graph."""

from collections import defaultdict
from statistics import median_low

from .tc_structure import Structure
from .tc_search_budget import checkpoint, timed
from .tc_floorplan import Floorplan, Grammar
from .tc_layout_invariants import check_invariants, mandatory_failures
from .tc_place import place_compact_grid
from .tc_routing_skeleton import build_skeleton

RIGID = {"register_bank", "carry_chain", "repeat"}
STRATEGIES = {
    "register_bank": "shared_pitch", "carry_chain": "ordered_slices",
    "repeat": "copy_offsets", "chain": "chain", "attach": "attach",
    "fanout": "fork", "mux_tree": "join", "tree": "join", "fanin": "join",
    "fork_join": "fork_join", "feedback": "feedback",
}


def selected_regions(item):
    """Only the selected tree owns nodes. Never hide a rigid child in a soft group."""
    if item.kind in RIGID:
        yield item
        return
    children = [region for child in item.children for region in selected_regions(child)]
    if item.kind in STRATEGIES and not any(c.kind in RIGID for c in children):
        yield item
    else:
        yield from children


def _variants(grammar, item):
    if item.kind == "primitive":
        yield "single", {item.nodes[0]: (0, 0)}
        return
    raw = grammar.layout(item).slots
    xs, ys = (sorted(set(axis)) for axis in zip(*raw.values()))
    native = {n: (xs.index(x), ys.index(y)) for n, (x, y) in raw.items()}
    yield "native", native
    if item.kind == "chain" and len(item.nodes) >= 4:
        pitch = (len(item.nodes)+1)//2
        yield "folded", {n: (i if i < pitch else 2*pitch-i-1, i//pitch)
                         for i, n in enumerate(item.nodes)}
    if item.kind in {"chain", "attach", "fanout", "tree", "fanin"}:
        yield "vertical", {n: (y, x) for n, (x, y) in native.items()}


def _seed(graph, count):
    initial = place_compact_grid(graph, cols_target=count, pitch_y=8)
    columns = defaultdict(list)
    for n, (x, y) in initial.items():
        columns[x].append((y, n))
    height = max(map(len, columns.values()))
    slots = {node: (x, (height-len(column))//2+y)
             for x, (_, column) in enumerate(sorted(columns.items()))
             for y, (_, node) in enumerate(sorted(column))}
    return Floorplan(slots, {}, {}, {}, [], [], [])


def _nearby(x, y, left, right, bottom):
    """Visit legal origins in increasing Manhattan distance."""
    x, y = min(right, max(left, x)), min(bottom, max(0, y))
    for radius in range(right-left+bottom+1):
        for dx in range(max(-radius, left-x), min(radius, right-x)+1):
            dy = radius-abs(dx)
            if y >= dy:
                yield x+dx, y-dy
            if dy and y+dy <= bottom:
                yield x+dx, y+dy


@timed("placement")
def regional_plan(graph, recognition, config, count, base, *, guided=False):
    """Keep rigid templates fixed and trial-place flexible groups around their nets."""
    groups = list(selected_regions(recognition.root))
    flexible = [item for item in groups if item.kind not in RIGID]
    owner_hint = {}
    if guided:
        # Keep every existing placement unit intact, including a MUX tree
        # that extends beyond the inferred join. Only claim free primitives.
        assigned = {n for item in groups for n in item.nodes}
        for region in recognition.regions:
            for n in region.members:
                owner_hint[n] = region.id
                if n not in assigned:
                    flexible.append(Structure(f"primitive:{n}", "primitive", (n,)))
    if not flexible:
        return None
    from .tc_region_physical import grid_capacity
    max_columns, max_rows = grid_capacity(config)
    plan = base or _seed(graph, count)
    seed = plan.slots
    fixed = {n for n, role in recognition.roles.items() if role == "io"}
    records = []
    for item in groups:
        if item.kind in RIGID:
            fixed.update(item.nodes)
            records.append(dict(id=item.id, kind=item.kind, nodes=item.nodes,
                                strategy=STRATEGIES[item.kind], variant="fixed"))
    slots = {n: seed[n] for n in sorted(fixed)}
    occupied = set(slots.values())
    free = set(seed)-fixed
    if not free:
        return None
    left = min(seed[n][0] for n in free)
    right = max(seed[n][0] for n in free)
    bottom = max(y for x, y in seed.values())
    grammar = Grammar(graph, recognition, config, orientation="wide", compact=True)
    edges = defaultdict(list)
    for net in recognition.nets.values():
        for pin in net.sinks:
            edge = (net.driver, pin)
            edges[net.id].append(edge)
            edges[pin.node].append(edge)

    def trial(item, *, recovery=False):
        members = set(item.nodes)
        links = [edge for n in item.nodes for edge in edges[n]
                 if edge[0].node == n or edge[0].node not in members]
        anchors = [slots[p.node] for edge in links for p in edge if p.node in slots]
        # Large templates already account for all pins in their geometry.
        # Pull free primitives toward the data pins of those templates.
        internal = set()
        if item.kind == "primitive":
            internal = {(driver.node, sink.node) for driver, sink in links
                        if sink.role == "DATA" and driver.node in owner_hint
                        and owner_hint[driver.node] == owner_hint.get(sink.node)}
        for a, b in sorted(internal):
            for n in (a, b):
                if n not in members:
                    anchors.append(slots.get(n, seed[n]))
        center = [median_low([seed[n][axis] for n in members]+[p[axis] for p in anchors])
                  for axis in (0, 1)]
        best = None
        tested = 0
        if recovery:
            # A soft template that cannot fit may still occupy a compact
            # patch of the same free field. Never unpack a rigid template.
            variants = []
            widths = {1, min(right-left+1, max(2, int(len(members)**0.5))), right-left+1}
            for width in sorted(widths):
                shape = {}
                for i, n in enumerate(item.nodes):
                    row, column = divmod(i, width)
                    if item.kind == "chain" and row % 2:
                        column = width - column - 1
                    shape[n] = column, row
                variants.append(("local_pack", shape))
        else:
            variants = _variants(grammar, item)
        for variant, shape in variants:
            width = max(x for x, y in shape.values())
            height = max(y for x, y in shape.values())
            if (height >= max_rows or width >= max_columns or width > right-left
                    or len(set(shape.values())) != len(shape)):
                continue
            attempts = 0
            for x, y in _nearby(center[0]-width//2, center[1]-height//2,
                                left, right-width, min(bottom+1, max_rows-1-height)):
                if any((x+i, y+j) in occupied for i, j in shape.values()):
                    continue
                points = {n: (x+i, y+j) for n, (i, j) in shape.items()}
                cost = 24*max(0, y+height-bottom)
                for driver, sink in links:
                    a, b = (points.get(p.node) or slots.get(p.node) or seed[p.node]
                            for p in (driver, sink))
                    dx = 10*(b[0]-a[0])+sink.offset[0]-driver.offset[0]
                    dy = 8*(b[1]-a[1])+sink.offset[1]-driver.offset[1]
                    cost += abs(dx)+abs(dy)+3*(dx < 0)
                    if (driver.node, sink.node) in internal:
                        cost += abs(dx)+abs(dy)
                if best is None or cost < best[0]:
                    best = cost, variant, points
                tested += 1
                attempts += 1
                if attempts >= config.placement.candidate_limit//4+1:
                    break
        if best:
            cost, variant, points = best
            return points, dict(id=item.id, kind=item.kind, nodes=item.nodes,
                                strategy=STRATEGIES.get(item.kind, "free"), variant=variant,
                                guided_edges=len(internal), trials=tested, estimated_cost=cost)
        return None

    def priority(item):
        # Preserve space for large units first. Prefer recognized data groups
        # over unrelated logic only among units of the same size.
        guided_item = any(n in owner_hint for n in item.nodes)
        return -len(item.nodes), not guided_item, min(seed[n] for n in item.nodes), item.id

    repairs = []
    for item in sorted(flexible, key=priority):
        checkpoint()
        result = trial(item)
        if result is None:
            if not config.hierarchy.local_fallback:
                raise RuntimeError(f"No local geometry for {item.id}")
            repairs.append(item.id)
            result = trial(item, recovery=True)
            if result is None:
                continue
        points, record = result
        records.append(record)
        slots.update(points)
        occupied.update(points.values())
        bottom = max(bottom, max(y for x, y in points.values()))

    # Singletons and only the groups that could not fit use free placement.
    singles = sorted(free-slots.keys(), key=lambda n: (seed[n], n))
    for n in singles:
        checkpoint()
        point = next((p for p in _nearby(*seed[n], left, right, min(bottom+1, max_rows-1))
                      if p not in occupied), None)
        if point is None:
            raise RuntimeError(f"No free slot under {config.canvas_target} height limit")
        slots[n] = point
        occupied.add(point)
        bottom = max(bottom, point[1])
    if singles:
        records.append(dict(kind="unstructured", strategy="free", nodes=singles))
    if slots.keys() != seed.keys() or len(occupied) != len(seed):
        raise RuntimeError("Regional placement lost or overlapped components")
    # The channel router requires dense column indices. Rigid template columns
    # precede the flexible field and therefore keep their equality groups.
    xs = {x: i for i, x in enumerate(sorted({x for x, y in occupied}))}
    plan.slots = {n: (xs[x], y) for n, (x, y) in slots.items()}
    plan.invariants = check_invariants(graph, recognition, plan.slots)
    if mandatory_failures(plan.invariants):
        raise RuntimeError("Regional placement violates rigid geometry")
    skeleton = build_skeleton(recognition, plan.slots)
    plan.guides.append(skeleton)
    owner = {n: i for i, r in enumerate(records) if r["strategy"] != "free" for n in r["nodes"]}
    internal = [net.id for net in recognition.nets.values()
                if net.id in owner and net.sinks and all(owner.get(p.node) == owner[net.id] for p in net.sinks)]
    report = dict(regions=records, guided=guided, ports=sorted(n for n in fixed if recognition.roles[n] == "io"),
                  ordered_buses=recognition.logical_buses,
                  control_nets=[s["net"] for s in skeleton["control_spines"]],
                  feedback_nets=[s["net"] for s in skeleton["feedback_corridors"]],
                  local_repairs=repairs, internal_nets=internal,
                  skeleton={k: len(skeleton[k]) for k in ("control_spines", "feedback_corridors",
                                                         "data_buses", "fanout_trunks")})
    plan.guides.append(dict(kind="regional_bands", control_nets=report["control_nets"],
                            feedback_nets=report["feedback_nets"]))
    return plan, report
