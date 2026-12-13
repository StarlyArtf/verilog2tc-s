"""Producer-Consumer Layout (PCL).

Plan producer outputs and their consumer taps before placing component bodies.
Products with several consumers get shared trunks; local taps form branches.
"""
from collections import Counter, defaultdict
from math import isqrt
from dataclasses import dataclass
from graphlib import TopologicalSorter
from statistics import median

from .tc_channels import Tracks
from .tc_geometry import footprint, transform
from .tc_primitives import DECODER_PIN, DECODER_PINS, latched_input
from .tc_ram import port_offsets
from .tc_routing_skeleton import SchematicTrack
from .tc_search_budget import checkpoint, timed
from .tc_topology import HIGH_FANOUT, strongly_connected


@dataclass(frozen=True)
class Product:
    source: int
    driver: int
    outlet: int
    taps: tuple  # (consumer block, input pin offset, feedback)


@dataclass
class Plan:
    members: dict
    boxes: dict
    products: list
    trunks: dict
    rank: dict
    incoming: dict
    outgoing: dict
    banks: tuple
    demand: dict
    pressure: Counter
    connected: bool = False


@timed("placement")
def plan_products(graph, nets, recognition=None):
    """Collapse physical stacks, then schedule every product, including intermediates."""
    members = {}
    parts = {}
    boxes = {}
    shapes = {}
    for n in graph.nodes:
        i, kind = n["id"], n["kind"]
        if kind in ("sram_read", "sram_write", DECODER_PIN):
            continue
        offsets = {i: (0, 0)}
        if kind == "sram_bank":
            for j, dy in enumerate(port_offsets(*n["settings"][1:3]), 1):
                offsets[i+j] = (0, dy)
        elif kind in DECODER_PINS:
            offsets.update({i+1+j: pin for j, pin in enumerate(DECODER_PINS[kind])})
        members[i] = offsets
        points = []
        for part, offset in offsets.items():
            parts[part] = i
            shape = shapes[part] = footprint(graph.nodes[part]["kind"], offset)
            points.extend((*shape.body, *shape.inputs, *shape.outputs))
        x, y = zip(*points)
        boxes[i] = (min(x), min(y), max(x), max(y))

    # Contract each register bank only for scheduling. Pin and net identities
    # remain distinct, including when different registers feed different stages.
    if recognition is None:
        from .tc_structure import recognize
        recognition = recognize(graph, nets)
    banks = []
    def collect(item):
        if item.kind == "register_bank" and len(item.nodes) > 1:
            banks.append(tuple(item.nodes))
        else:
            for child in item.children:
                collect(child)
    collect(recognition.root)
    unit = {i: i for i in members}
    for bank in banks:
        unit.update(dict.fromkeys(bank, bank[0]))
    edges = [[] for _ in graph.nodes]
    for src, net in nets.items():
        edges[unit[parts[src]]].extend(unit[parts[p.node]] for p in net.sinks)
    cycle = {i: group for group, nodes in enumerate(strongly_connected(edges)) for i in nodes}
    children = {i: set() for i in unit.values()}
    incoming, outgoing = defaultdict(list), defaultdict(list)
    products = []
    for src, net in nets.items():
        driver = parts[src]
        outlet = shapes[src].output[1]
        taps = []
        for p in net.sinks:
            dst = parts[p.node]
            offset = shapes[p.node].inputs[p.index][1]
            back = (unit[driver] in cycle and cycle[unit[driver]] == cycle.get(unit[dst])
                    and latched_input(graph.nodes[p.node], p.index))
            taps.append((dst, offset, back))
            if not back:
                children[unit[driver]].add(unit[dst])
                incoming[dst].append((driver, outlet-offset, src))
                outgoing[driver].append((dst, offset-outlet, src))
        products.append(Product(src, driver, outlet, tuple(taps)))

    # Latest feasible production stage keeps short paths next to their consumers.
    distance = {}
    for i in TopologicalSorter(children).static_order():
        distance[i] = max((distance[j]+1 for j in children[i]), default=0)
    last = max(distance.values()) + 1
    rank = {i: 0 if graph.nodes[i]["kind"] == "cc_input" else last-distance[unit[i]]
            for i in members}
    # Each product consumes a single crossing on each intervening cut, even
    # when dozens of sinks share it. Count feedback in physical demand too.
    delta = Counter()
    ranks = sorted(set(rank.values()))
    before = dict(zip(ranks, [ranks[0], *ranks[:-1]]))
    trunks = {}
    for product in products:
        start = rank[product.driver]
        sinks = [rank[n] for n, _, _ in product.taps]
        lo, hi = min([start, *sinks]), max([start, *sinks])
        delta[lo] += 1
        delta[hi] -= 1
        if len(sinks) < 2:
            continue
        if len(sinks) >= HIGH_FANOUT:
            # Minimize aggregate lateral branch distance. Place the trunk in
            # the gap on the input side of the median sink, even for feedback.
            target = sorted(sinks)[(len(sinks)-1)//2]
            preferred = before[target]
            trunks[product.source] = (preferred, preferred)
        else:
            forward = [rank[n] for n, _, back in product.taps if not back]
            trunks[product.source] = (start, before[min(forward)] if forward else start)
    demand = {}
    live = 0
    for r in ranks:
        live += delta[r]
        demand[r] = live
    return Plan(members, boxes, products, trunks, rank, incoming, outgoing,
                tuple(banks), demand, Counter())


def _spacing(plan, config, variant):
    """Scale free rows with peak crossing demand; widen local gaps on failed routes."""
    peak = max(plan.demand.values(), default=0)
    extra = max(0, isqrt(peak)-4)
    # Search both orientations at the initial spacing. With a legal candidate
    # already retained, reclaim spare capacity; otherwise expand on retries.
    step = variant // 2
    shrink = plan.connected and extra >= 2
    adjustment = -min(extra, 2*step) if shrink else step
    gap = max(2, config.layout.component_spacing-2,
              config.geometry.minimum_component_gap) + extra + adjustment
    base = max(config.layout.pin_clearance + 1, config.layout.layer_spacing,
               config.geometry.minimum_layer_gap)
    gaps = {r: base + max(0, max(0, isqrt(load)-4)//2 + (-step if shrink else step))
            + plan.pressure[r] for r, load in plan.demand.items()}
    return gap, gaps


def _align_banks(plan, stages, y, gap):
    """Keep all registers contiguous, in verified bit order, with constant pitch."""
    bank_of = {n: bank for bank in plan.banks for n in bank}
    for stage in stages:
        if not any(i in bank_of for i in stage):
            continue
        order = []
        placed = set()
        for i in sorted(stage, key=lambda i: (y[i], i)):
            if i not in placed:
                group = bank_of.get(i, (i,))
                order.extend(group)
                placed.update(group)
        top = min(plan.boxes[i][1] for i in stage)
        bottom = max(plan.boxes[i][3] for i in stage)
        pitch = bottom-top+1+gap
        center = round(median(y[i] for i in stage))
        for j, i in enumerate(order):
            y[i] = center + (j-len(order)//2)*pitch


def _pack(items, desired, boxes, gap, io):
    """Least-squares projection of tap ordinates onto non-overlapping intervals."""
    ordered = sorted(items, key=lambda i: (desired[i], i))
    offsets = {}
    blocks = []
    cursor = 0
    for i in ordered:
        top, bottom = boxes[i][1], boxes[i][3]
        offsets[i] = cursor - top
        cursor += max(8 if i in io else 0, bottom-top+1+gap)
        blocks.append((desired[i]-offsets[i], 1))
        while len(blocks) > 1:
            a, na = blocks[-2]
            b, nb = blocks[-1]
            if a*nb <= b*na:
                break
            blocks[-2:] = [(a+b, na+nb)]
    values = (round(total/count) for total, count in blocks for _ in range(count))
    return {i: offsets[i]+v for i, v in zip(ordered, values)}


def _tap_order(graph, plan, stages, gap, variant):
    # Back-propagate consumer pin positions, then pull consumers toward shared products.
    io = {i for i in plan.members if graph.nodes[i]["kind"] in ("cc_input", "cc_output")}
    y = {}
    fanout = {p.source: len(p.taps) for p in plan.products}
    for stage in reversed(stages):
        desired = {}
        for j, i in enumerate(stage):
            anchors = [y[n]+dy for n, dy, _ in plan.outgoing[i]]
            desired[i] = median(anchors) if anchors else 8*(j-(len(stage)-1)/2)
        y.update(_pack(stage, desired, plan.boxes, gap, io))

    for _ in range(1 + variant % 2):
        for sweep in (stages, reversed(stages)):
            for stage in sweep:
                targets = {}
                for i in stage:
                    total, weight = y[i], 1
                    for n, dy, src in plan.incoming[i] + plan.outgoing[i]:
                        # A global enable must not pull unrelated consumers together.
                        w = 2 / fanout[src]
                        total += (y[n]+dy)*w
                        weight += w
                    targets[i] = total / weight
                y.update(_pack(stage, targets, plan.boxes, gap, io))
    return y


def route_products(graph, nets, config, plan, variant):
    from .tc_route import MazeRouter
    checkpoint()
    columns = defaultdict(list)
    for i, rank in plan.rank.items():
        columns[rank].append(i)
    ranks = sorted(columns)
    stages = [columns[r] for r in ranks]
    gap, clearances = _spacing(plan, config, variant)
    pitch = max(config.routing.wire_spacing, config.geometry.wire_clearance)
    y = _tap_order(graph, plan, stages, gap, variant)
    _align_banks(plan, stages, y, gap)
    # Interval-color the shared product spans. Direct products need no dedicated lane.
    lanes = defaultdict(Tracks)
    assignments = {}
    for product in sorted(plan.products, key=lambda p: (-len(p.taps), p.source)):
        if product.source not in plan.trunks:
            continue
        first, last = plan.trunks[product.source]
        rank = last if variant % 2 and last in columns else first
        projections = [y[product.driver]+product.outlet]
        projections.extend(y[n]+dy for n, dy, _ in product.taps)
        lo, hi = min(projections), max(projections)
        if hi <= lo:
            continue
        band = lanes[rank]
        lane = band.available(lo, hi)
        band.reserve(lane, lo, hi)
        assignments[product.source] = (rank, lane, lo, hi)

    x, origins = {}, {}
    cursor = 0
    for rank, stage in zip(ranks, stages):
        clearance = clearances[rank]
        axis = cursor - min(plan.boxes[i][0] for i in stage)
        x.update(dict.fromkeys(stage, axis))
        right = axis + max(plan.boxes[i][2] for i in stage)
        origins[rank] = right + clearance
        cursor = origins[rank] + max(0, len(lanes[rank].lanes)-1)*pitch + clearance
    # Rotate the entire signal field only when its native devices allow it.
    horizontal = (variant % 2 and config.placement.allow_rotations
                  and not any(n["kind"].startswith("sram") for n in graph.nodes))
    rot = int(horizontal)
    positions = {part: transform((x[i]+dx, y[i]+dy), (0, 0), rot)
                 for i, members in plan.members.items() for part, (dx, dy) in members.items()}
    rotations = dict.fromkeys(positions, rot)
    tracks = {}
    for src, (rank, lane, lo, hi) in assignments.items():
        coordinate = origins[rank]+lane*pitch
        start, end = (-hi, -lo) if horizontal else (lo, hi)
        kind = "PCL Fanout" if len(nets[src].sinks) >= HIGH_FANOUT else "Shared Trunk"
        tracks[src] = SchematicTrack(src, kind, not horizontal, coordinate,
                                     start, end, ())
    router = MazeRouter(graph, positions, config=config, nets=nets, rotations=rotations, tracks=tracks)
    ok, failures = router.route_all(config.routing.ripup_iterations, fanout_first=True)
    if not ok:
        failed = set(router.failed_nets)
        hot = Counter()
        for p in plan.products:
            if p.source in failed:
                hot[plan.rank[p.driver]] += 1
                for n, _, _ in p.taps:
                    hot[plan.rank[n]] += 1
        ranks_before = dict(zip(ranks[1:], ranks))
        for r, count in hot.items():
            for side in {r, ranks_before.get(r, r)}:
                plan.pressure[side] = min(6, plan.pressure[side]+isqrt(count))
        raise RuntimeError(f"PCL could not connect {failures} nets")
    router.refine_schematic_routes(2, net_ids=set(nets)-set(tracks))
    trace = {
        "spacing": {"component_gap": gap, "clearance": clearances, "cut_demand": plan.demand,
                    "congestion_extra": dict(plan.pressure)},
        "register_banks": list(plan.banks),
        "direction": "down" if horizontal else "right",
        "stages": [sorted(stage, key=y.get) for stage in stages],
        "shared_products": sorted(plan.trunks),
        "routed_trunks": sorted(router.guided_spans),
        "products": [
            {"source": p.source, "producer": p.driver, "consumers": [
                {"block": n, "input_offset": dy, "feedback": back}
                for n, dy, back in p.taps],
             "trunk_stage": assignments[p.source][0] if p.source in assignments else None,
             "lane": assignments[p.source][1] if p.source in assignments else None}
            for p in plan.products
        ],
    }
    return positions, router.export_wires(), rotations, trace
