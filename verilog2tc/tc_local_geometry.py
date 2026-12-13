"""Bounded local placement moves on a routed physical board."""

from collections import defaultdict
from itertools import combinations, islice
import time

from .tc_geometry import layout_footprint, transform
from .tc_layout_invariants import PORT_KINDS
from .tc_primitives import DECODER_PIN, DECODER_PINS, SEQ_KINDS
from .tc_space_metrics import reserved_cells
from .tc_topology_compaction import _reroute, _rigid_groups
from .tc_validation import layout_components


class _Neighborhood:
    def __init__(self, graph, recognition, stage, config):
        self.graph = graph
        self.recognition = recognition
        self.components = layout_components(graph, stage.board["components"])
        self.positions = [c["pos"] for c in self.components]
        self.bounds = stage.empty["bounds"]
        self.radius = config.placement.local_search_radius
        self.macro_variant_limit = config.hierarchy.macro_variant_limit
        self.cells = {}
        self.tile_owner = defaultdict(set)
        self.incident = defaultdict(set)
        self.pins = {}
        for node, component in enumerate(self.components):
            shape = layout_footprint(component["kind"], (0, 0), component["rot"])
            cells = reserved_cells([component], [shape])
            self.cells[node] = cells
            x, y = self.positions[node]
            for a, b in cells:
                self.tile_owner[x+a, y+b].add(node)
        for net, info in recognition.nets.items():
            pins = []
            for pin in (info.driver, *info.sinks):
                component = self.components[pin.node]
                pins.append((pin.node, transform(pin.offset, (0, 0), component["rot"])))
                self.incident[pin.node].add(net)
            self.pins[net] = pins

        fixed_kinds = PORT_KINDS | SEQ_KINDS | set(DECODER_PINS) | {DECODER_PIN}
        fixed = {n["id"] for n in graph.nodes if n["kind"] in fixed_kinds}
        fixed.update(n for group in _rigid_groups(recognition) for n in group)
        for item in recognition.structures:
            if item.kind == "mux_tree":
                fixed.update(item.nodes)
        fixed.update(t["net"] for t in stage.tracks if t["kind"] == "Logical Bus" and t["actual"])
        self.movable = set(range(len(self.positions))) - fixed
        self.hpwl = {net: self._pin_span(net, {}) for net in self.pins}

        cone = set()
        stack = [n["id"] for n in graph.nodes if n["kind"] == "cc_output"]
        while stack:
            node = stack.pop()
            if node in cone:
                continue
            cone.add(node)
            stack.extend(graph.nodes[node]["inputs"])
        self.result_cone = cone

    def point(self, node, offset, moves):
        x, y = moves.get(node, self.positions[node])
        return x+offset[0], y+offset[1]

    def _pin_span(self, net, moves):
        positions = [self.point(node, offset, moves) for node, offset in self.pins[net]]
        xs, ys = zip(*positions)
        return max(xs)-min(xs) + max(ys)-min(ys)

    def value(self, moves):
        nets = set().union(*(self.incident[node] for node in moves))
        def backtracking(net, proposal):
            driver, *sinks = self.pins[net]
            origin = self.point(*driver, proposal)
            dx, dy = transform((1, 0), (0, 0), self.components[driver[0]]["rot"])
            return sum(max(0, (origin[0]-x)*dx + (origin[1]-y)*dy)
                       for x, y in (self.point(*pin, proposal) for pin in sinks))

        return sum(self.hpwl[net] - self._pin_span(net, moves)
                   + (backtracking(net, {}) - backtracking(net, moves))/4 for net in nets)

    def can_place(self, moves):
        if not moves or not set(moves) <= self.movable:
            return False
        left, top, right, bottom = self.bounds
        proposal = set()
        selected = moves.keys()
        for node, (x, y) in moves.items():
            for a, b in self.cells[node]:
                cell = x+a, y+b
                if (cell in proposal or not left < cell[0] < right or not top <= cell[1] <= bottom
                        or self.tile_owner.get(cell, set()) - selected):
                    return False
                proposal.add(cell)
        return True

    def points(self, node):
        x, y = self.positions[node]
        offsets = (0, *range(2, self.radius+1, 2), *range(-2, -self.radius-1, -2))
        for dx in offsets:
            for dy in offsets:
                if (dx or dy) and self.can_place({node: (x+dx, y+dy)}):
                    yield x+dx, y+dy


def _distance(a, b):
    return abs(a[0]-b[0]) + abs(a[1]-b[1])


def _sink_candidates(layout):
    for node in sorted(layout.movable & layout.result_cone):
        net = layout.recognition.nets.get(node)
        if not net or net.role in {"CONTROL", "CLOCK", "RESET", "ENABLE", "CONSTANT"}:
            continue
        load_pins = [entry for entry in layout.pins[node][1:] if entry[0] in layout.result_cone]
        if not load_pins:
            continue
        _, offset = layout.pins[node][0]
        targets = [layout.point(dst, pin, {}) for dst, pin in load_pins]
        before = sum(_distance(layout.point(node, offset, {}), dst) for dst in targets)
        options = []
        for point in layout.points(node):
            move = {node: point}
            gain = before - sum(_distance(layout.point(node, offset, move), dst) for dst in targets)
            if gain > 0:
                options.append(((-gain, -layout.value(move), point), move))
        yield from sorted(options)[:3]


def _branch_groups(layout):
    recognized = set()
    for item in layout.recognition.structures:
        if item.kind != "fork_join":
            continue
        sink, entry = item.hints["root"], item.hints["entry"]
        internal = set(item.nodes) - {entry, sink}
        tails = tuple(n for n in dict.fromkeys(layout.graph.nodes[sink]["inputs"]) if n in internal)
        if len(tails) < 2:
            continue
        branches = []
        used = set()
        for tail in tails:
            nodes = set()
            stack = [tail]
            while stack:
                node = stack.pop()
                if node in internal and node not in nodes:
                    nodes.add(node)
                    stack.extend(layout.graph.nodes[node]["inputs"])
            if used & nodes or not nodes <= layout.movable:
                break
            used.update(nodes)
            branches.append((tail, tuple(sorted(nodes))))
        else:
            recognized.add((sink, tails))
            yield sink, branches

    for join in layout.graph.nodes:
        sink = join["id"]
        tails = tuple(src for src in dict.fromkeys(join["inputs"])
                      if src in layout.movable
                      and src in layout.recognition.nets
                      and all(pin.node == sink for pin in layout.recognition.nets[src].sinks))
        if len(tails) < 2 or (sink, tails) in recognized:
            continue
        operands = [set(layout.graph.nodes[node]["inputs"]) for node in tails]
        if set.intersection(*operands) and not any(pins & set(tails) for pins in operands):
            yield sink, [(n, (n,)) for n in tails]


def _fold_candidates(layout):
    for sink, branches in _branch_groups(layout):
        xs = [layout.positions[tail][0] for tail, _ in branches]
        if min(xs) == max(xs):
            continue
        # Stack independent regions in input-pin order. Each branch moves as
        # a unit, with its original offsets and physical escape envelope.
        rows, relative = {}, {}
        cursor = 0
        for tail, nodes in branches:
            tx, ty = layout.positions[tail]
            offsets = {n: (layout.positions[n][0]-tx, layout.positions[n][1]-ty) for n in nodes}
            relative[tail] = offsets
            levels = [dy+b for n, (_,dy) in offsets.items() for _,b in layout.cells[n]]
            rows[tail] = cursor - min(levels)
            cursor += max(levels)-min(levels)+1
        end_x, end_y = layout.positions[sink]
        for x in sorted({min(xs), max(xs), sum(xs)//len(xs), min(end_x-1, max(xs)+2)}):
            for base in (min(layout.positions[tail][1] for tail, _ in branches), end_y-cursor//2):
                move = {n: (x+dx, base+rows[tail]+dy)
                        for tail, offsets in relative.items() for n,(dx,dy) in offsets.items()}
                if layout.can_place(move):
                    yield (-(max(xs)-min(xs)), -layout.value(move), tuple(move.values())), move


def _reorder_candidates(layout):
    for a,b in combinations(sorted(layout.movable), 2):
        pa, pb = layout.positions[a], layout.positions[b]
        if _distance(pa, pb) > layout.radius:
            continue
        connected = set(layout.graph.nodes[a]["inputs"]) & set(layout.graph.nodes[b]["inputs"])
        left_net = layout.recognition.nets.get(a)
        right_net = layout.recognition.nets.get(b)
        if not connected and not (
                left_net and right_net
                and {p.node for p in left_net.sinks} & {p.node for p in right_net.sinks}):
            continue
        if a in layout.graph.nodes[b]["inputs"] or b in layout.graph.nodes[a]["inputs"]:
            continue
        for first, second in (((pb[0], pa[1]), (pa[0], pb[1])),
                              ((pa[0], pb[1]), (pb[0], pa[1])), (pb, pa)):
            move = {a: first, b: second}
            if first != pa and layout.can_place(move):
                yield (-layout.value(move), _distance(pa,pb), tuple(move.values())), move


def _local_envelope(layout, node):
    """Bounding box of nearby linked footprints plus the candidate footprint."""
    anchor = layout.positions[node]
    neighbors = {n for net in layout.incident[node] for n, _ in layout.pins[net] if n != node}
    nearby = sorted((n for n in neighbors if _distance(anchor, layout.positions[n]) <= layout.radius),
                    key=lambda n: (
                        _distance(anchor, layout.positions[n]), n
                    ))[:layout.macro_variant_limit]
    cells = {(layout.positions[n][0]+a, layout.positions[n][1]+b)
             for n in nearby for a,b in layout.cells[n]}
    if not cells:
        return lambda point: 0
    xs, ys = zip(*cells)
    left, top, right, bottom = min(xs), min(ys), max(xs), max(ys)
    nx, ny = zip(*layout.cells[node])
    low_x, low_y, high_x, high_y = min(nx), min(ny), max(nx), max(ny)

    def measure(point):
        x,y = point
        return ((max(right, x+high_x)-min(left, x+low_x)+1)
                * (max(bottom, y+high_y)-min(top, y+low_y)+1))

    return measure


def _compact_candidates(layout):
    for node in sorted(layout.movable):
        x,y = layout.positions[node]
        envelope = _local_envelope(layout, node)
        before = envelope((x,y))
        options = []
        for a,b in layout.points(node):
            if a == x or b == y:
                continue
            move = {node: (a,b)}
            gain = layout.value(move)
            gap = before - envelope((a,b))
            if gain > 0 or gap > 0:
                options.append(((-gain, -gap, (a,b)), move))
        yield from sorted(options)[:5]


def _attachment_cost(graph, pairs, stage):
    if not pairs:
        return 0
    parts = layout_components(graph, stage.board["components"])
    return sum(_distance(parts[a]["pos"], parts[b]["pos"]) for a, b in pairs)


def _objective(stage):
    m = stage.metrics
    return (m["layout_area"], m["largest_empty_rectangle"]["area"],
            m["total_wire_length"], m["crossing_count"], m["bend_count"])


def optimize_local_geometry(graph, recognition, before, config):
    """Try four local operators, committing only independently checked boards."""
    operations = {
        "sink_driven": _sink_candidates,
        "fork_join_folding": _fold_candidates,
        "local_reordering": _reorder_candidates,
        "two_dimensional_compaction": _compact_candidates,
    }
    pairs = [item.nodes for item in recognition.structures
             if item.kind == "attach" and item.hints.get("output_adapter")]
    protected = {track["net"] for track in before.tracks if track["kind"] == "Logical Bus" and track["actual"]}
    stages, trace = {"before": before}, {}
    current = before
    refinement_started = time.monotonic()
    refinement_budget = config.optimization.phase_time_budgets_seconds.refinement
    for name, generate in operations.items():
        if (refinement_budget > 0
                and time.monotonic() - refinement_started > refinement_budget):
            raise RuntimeError("Local geometry refinement time budget exhausted")
        layout = _Neighborhood(graph, recognition, current, config)
        attempts = []
        trace[name] = attempts
        ordered = sorted(generate(layout), key=lambda entry: (entry[0], tuple(entry[1].items())))
        winner = None
        initial_cost = _attachment_cost(graph, pairs, current)
        for rank, moves in islice(ordered, config.placement.candidate_limit):
            if (refinement_budget > 0
                    and time.monotonic() - refinement_started > refinement_budget):
                raise RuntimeError("Local geometry refinement time budget exhausted")
            record = {"moves": moves, "accepted": False}
            if name == "two_dimensional_compaction":
                record["local_envelope_area_reduction"] = -rank[1]
            attempts.append(record)
            try:
                trial, routed = _reroute(graph, recognition, current, moves, config, protected)
            except (AssertionError, ValueError, RuntimeError) as error:
                record["reason"] = str(error)
                continue
            metrics = trial.metrics
            record.update(routed, objective=_objective(trial))
            if (metrics["crossing_count"] > current.metrics["crossing_count"]
                    or metrics["total_wire_length"] > current.metrics["total_wire_length"]
                    or (before.metrics["io_types_wire_length"] is not None
                        and metrics["io_types_wire_length"] > before.metrics["io_types_wire_length"])
                    or _objective(trial) >= _objective(current)):
                record["reason"] = "layout, routing, or shared selector input constraint"
                continue
            # Prefer a short assembly link among legal routed alternatives.
            # A sufficient reduction in total wiring can offset separation.
            distance = _attachment_cost(graph, pairs, trial)
            rank_key = ((metrics["total_wire_length"] + 4*distance) if pairs else 0, _objective(trial))
            if distance > initial_cost and rank_key[0] >= current.metrics["total_wire_length"] + 4*initial_cost:
                record["reason"] = "assembly separation outweighs wire savings"
                continue
            if winner is None or rank_key < winner[2]:
                winner = trial, record, rank_key
        if winner:
            current, record, _ = winner
            record["accepted"] = True
        stages[name] = current
    return stages, trace
