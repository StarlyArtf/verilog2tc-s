"""Generate initial geometry candidates from topology patterns."""

from __future__ import annotations

from dataclasses import dataclass, field
import math

from .tc_geometry import footprint
from .tc_layout_invariants import PORT_KINDS, port_order


@dataclass(frozen=True)
class PatternCandidate:
    name: str
    pattern_id: str
    pattern_kind: str
    positions: dict[int, tuple[int, int]]
    rotations: dict[int, int]
    strategy: str
    metadata: dict = field(default_factory=dict, compare=False)

    def to_dict(self):
        return {
            "name": self.name,
            "pattern": self.pattern_id,
            "pattern_kind": self.pattern_kind,
            "strategy": self.strategy,
            **self.metadata,
        }


def _kind_span(kind, rotation=0):
    shape = footprint(kind, (0, 0), rotation)
    points = (*shape.body, *shape.inputs, *shape.outputs)
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    return max(xs)-min(xs)+1, max(ys)-min(ys)+1


def _input_offset(graph, node):
    shape = footprint(graph.nodes[node]["kind"], (0, 0), 0)
    return shape.inputs[0] if shape.inputs else (0, 0)


def _output_offset(graph, node):
    shape = footprint(graph.nodes[node]["kind"], (0, 0), 0)
    return shape.output if shape.output is not None else (0, 0)


def _fill_ports(graph, positions, *, input_gap=8, output_gap=8, pitch=8):
    result = dict(positions)
    internal = [
        point for node, point in result.items()
        if graph.nodes[node]["kind"] not in PORT_KINDS
    ]
    if internal:
        center_y = round(sum(y for _, y in internal) / len(internal))
        min_x = min(x for x, _ in internal)
        max_x = max(x for x, _ in internal)
    else:
        center_y, min_x, max_x = 0, 0, 0
    for kind, side in (("cc_input", -1), ("cc_output", 1)):
        nodes = port_order(graph.nodes, kind)
        if not nodes:
            continue
        spacing = 8
        offset = center_y - ((len(nodes)-1)*spacing)//2
        for index, node in enumerate(nodes):
            if node in result:
                continue
            shape = footprint(kind, (0, 0), 0)
            own_x = min(point[0] for point in shape.body)
            x = (min_x - input_gap - max(
                point[0] for point in (*shape.body, *shape.inputs, *shape.outputs)
            ) if side < 0 else max_x + output_gap - own_x)
            result[node] = x, offset + index*spacing
    return result


def _fork_candidates(graph, pattern):
    if not pattern.anchor_nodes:
        return []
    driver = pattern.anchor_nodes[0]
    if graph.nodes[driver]["kind"] not in {"cc_input", "constant", "on", "off"}:
        return []
    consumers = [
        node["id"] for node in graph.nodes
        if node["id"] != driver and driver in node["inputs"]
    ]
    if len(consumers) < 2:
        return []
    consumers = list(dict.fromkeys(consumers))
    other = [
        node["id"] for node in graph.nodes
        if node["id"] != driver and node["id"] not in consumers
        and node["kind"] not in PORT_KINDS
    ]
    if other:
        return []
    driver_shape = footprint(graph.nodes[driver]["kind"], (0, 0), 0)
    source_x = driver_shape.output[0] if driver_shape.output is not None else 0
    gap = 2
    pitch_x = max(
        10,
        max((_kind_span(graph.nodes[node]["kind"])[0] for node in consumers),
            default=5) + 4,
    )
    pitch_y = 8
    candidates = []

    def add(name, columns, alternate=False):
        positions = {driver: (0, 0)}
        rows = math.ceil(len(consumers)/columns)
        for index, node in enumerate(consumers):
            column = index % columns
            row = index // columns
            width = _kind_span(graph.nodes[node]["kind"])[0]
            own = _input_offset(graph, node)
            target_x = source_x + gap + column*pitch_x
            y = (row - (rows-1)/2) * pitch_y
            if alternate:
                y += pitch_y/2 if column % 2 else 0
            positions[node] = (
                round(target_x - own[0]),
                round(y - own[1]),
            )
        positions = _fill_ports(graph, positions, pitch=pitch_y)
        candidates.append(PatternCandidate(
            name,
            pattern.id,
            pattern.kind,
            positions,
            {node: 0 for node in positions},
            "compact_fork_grid" if columns > 1 else "single_side_fork",
            {
                "consumer_count": len(consumers),
                "columns": columns,
                "rows": rows,
                "vertical_span": (rows-1)*pitch_y,
            },
        ))

    add("fork-one-side", 1)
    add("fork-two-side", 2, alternate=True)
    add("fork-grid", max(2, math.ceil(math.sqrt(len(consumers)))))
    return candidates


def _chain_candidates(graph, pattern, config):
    """Place each real sink pin along the preceding output's rotated axis."""
    nodes = pattern.nodes
    if len(nodes) < 2:
        return []
    directions = ((1, 0), (0, 1), (-1, 0), (0, -1))
    variants = [("horizontal", [0]*len(nodes))]
    if config.placement.allow_rotations:
        variants.extend((name, [rotation]*len(nodes))
                        for rotation, name in enumerate(("down", "reverse", "up"), 1))
        if len(nodes) >= 3:
            corner = len(nodes)//2
            variants.append(("folded", [0]*corner + [1] + [2]*(len(nodes)-corner-1)))
    candidates = []
    for name, angles in variants:
        rotations = dict(zip(nodes, angles, strict=True))
        positions = {nodes[0]: (0, 0)}
        for source, sink in zip(nodes, nodes[1:]):
            output = footprint(graph.nodes[source]["kind"], positions[source], rotations[source]).output
            inputs = footprint(graph.nodes[sink]["kind"], (0, 0), rotations[sink]).inputs
            pin = inputs[graph.nodes[sink]["inputs"].index(source)]
            dx, dy = directions[rotations[source]]
            gap = 5 if rotations[source] != rotations[sink] else 2
            positions[sink] = (output[0]+dx*gap-pin[0], output[1]+dy*gap-pin[1])
        positions = _fill_ports(graph, positions, input_gap=5, output_gap=5)
        candidates.append(PatternCandidate(
            "chain-"+name, pattern.id, pattern.kind, positions,
            {node: rotations.get(node, 0) for node in positions},
            "pin_aligned_chain",
            {"folded": name == "folded", "chain_length": len(nodes),
             "local_axes": [directions[angle] for angle in angles[:-1]]},
        ))
    return candidates


def _mux_levels(pattern, graph):
    root = pattern.anchor_nodes[0] if pattern.anchor_nodes else None
    if root is None:
        return {}, []
    branches = pattern.hints.get("branches", {})
    levels = {root: 0}
    queue = [root]
    while queue:
        node = queue.pop(0)
        for child in branches.get(node, ()):
            if child in levels:
                continue
            levels[child] = levels[node]+1
            queue.append(child)
    internal = set(pattern.nodes)
    for node in internal:
        levels.setdefault(node, max(levels.values(), default=0)+1)
    return levels, sorted(internal, key=lambda n: (levels[n], n))


def _join_candidates(graph, pattern):
    if pattern.source != "recognition:mux_tree":
        root = pattern.anchor_nodes[0] if pattern.anchor_nodes else None
        inputs = graph.nodes[root]["inputs"] if root is not None else ()
        if len(inputs) < 2:
            return []
        candidates = []
        for name, reverse in (("join-symmetric", False), ("join-reverse-join", True)):
            positions = {}
            pitch = 12
            center = (len(inputs)-1)/2
            root_x = len(inputs)*pitch if not reverse else pitch*2
            positions[root] = (root_x, 0)
            for index, source in enumerate(inputs):
                y = round((index-center)*8)
                positions[source] = (
                    root_x - (len(inputs)-index)*pitch if not reverse else (index+1)*pitch,
                    y,
                )
            positions = _fill_ports(graph, positions)
            candidates.append(PatternCandidate(
                name, pattern.id, pattern.kind, positions,
                {node: 0 for node in positions},
                "reverse_join" if reverse else "symmetric_join",
                {"input_count": len(inputs)},
            ))
        return candidates

    levels, ordered = _mux_levels(pattern, graph)
    if not ordered:
        return []
    max_depth = max(levels.values())
    branches = pattern.hints.get("branches", {})
    inputs = port_order(graph.nodes, "cc_input")
    input_y = {
        node: round((index-(len(inputs)-1)/2)*8)
        for index, node in enumerate(inputs)
    }
    mux_y = {}
    for node in sorted(ordered, key=lambda item: (-levels[item], item)):
        children = branches.get(node, ())
        if children:
            ys = [mux_y[child] for child in children if child in mux_y]
            if ys:
                mux_y[node] = round(sum(ys)/len(ys))
                continue
        source_ys = [
            input_y[source] for source in graph.nodes[node]["inputs"][1:]
            if source in input_y
        ]
        mux_y[node] = round(sum(source_ys)/len(source_ys)) if source_ys else 0
    candidates = []
    for name, pitch_x, compact in (
        ("join-level-balanced", 6, True),
        ("join-symmetric", 7, False),
        ("join-reverse-join", 6, False),
    ):
        positions = {}
        for node in ordered:
            depth = levels[node]
            x = (max_depth-depth)*pitch_x
            y = mux_y.get(node, 0)
            if not compact:
                y = round(y*1.1)
            positions[node] = x, y
        min_x = min(x for x, _ in positions.values())
        for node in inputs:
            shape = footprint(graph.nodes[node]["kind"], (0, 0), 0)
            own_max = max(point[0] for point in (*shape.body, *shape.inputs, *shape.outputs))
            positions[node] = min_x - 4 - own_max, input_y[node]
        positions = _fill_ports(graph, positions)
        candidates.append(PatternCandidate(
            name,
            pattern.id,
            pattern.kind,
            positions,
            {node: 0 for node in positions},
            "level_balanced_mux" if compact else "recognized_mux_levels",
            {
                "mux_depth": max_depth+1,
                "mux_count": len(ordered),
                "input_columns": 1,
            },
        ))
    return candidates


def _fork_join_candidates(graph, pattern):
    if len(pattern.anchor_nodes) < 2:
        return []
    entry, root = pattern.anchor_nodes[:2]
    middle = [
        node for node in pattern.nodes if node not in {entry, root}
    ]
    if len(middle) < 2:
        return []
    candidates = []
    for name, rows in (("fork-join-parallel-rows", True),
                       ("fork-join-parallel-columns", False)):
        positions = {entry: (0, 0), root: (24, 0)}
        center = (len(middle)-1)/2
        for index, node in enumerate(middle):
            if rows:
                positions[node] = (12, round((index-center)*8))
            else:
                x = (index+1)*12
                y = -8 if index % 2 else 8
                positions[node] = (x, y)
        positions = _fill_ports(graph, positions)
        candidates.append(PatternCandidate(
            name, pattern.id, pattern.kind, positions,
            {node: 0 for node in positions},
            "parallel_branches",
            {"branch_count": len(middle)},
        ))
    return candidates


def _attach_candidates(graph, pattern):
    if len(pattern.nodes) != 2:
        return []
    auxiliary, anchor = pattern.nodes
    if any(
        node["id"] not in pattern.nodes
        and node["kind"] not in PORT_KINDS
        for node in graph.nodes
    ):
        return []
    candidates = []
    for name, point in (
        ("attach-left", (-10, 0)),
        ("attach-right", (10, 0)),
        ("attach-above", (0, -10)),
        ("attach-below", (0, 10)),
    ):
        positions = {anchor: (0, 0), auxiliary: point}
        positions = _fill_ports(graph, positions)
        candidates.append(PatternCandidate(
            name, pattern.id, pattern.kind, positions,
            {node: 0 for node in positions},
            "service_target_attachment",
            {"service_target": anchor},
        ))
    return candidates


def _loop_candidates(graph, pattern):
    nodes = [node for node in graph.topo_order() if node in pattern.nodes]
    if len(nodes) < 2:
        return []
    state = pattern.anchor_nodes[0] if pattern.anchor_nodes else nodes[0]
    others = [node for node in nodes if node != state]
    candidates = []
    for name, sign in (("loop-state-left", -1), ("loop-state-right", 1)):
        positions = {state: (0, 0)}
        for index, node in enumerate(others):
            positions[node] = (sign*(12+index*8), (index-(len(others)-1)/2)*8)
        positions = _fill_ports(graph, positions)
        candidates.append(PatternCandidate(
            name, pattern.id, pattern.kind, positions,
            {node: 0 for node in positions},
            "state_anchored_loop",
            {"state_anchor": state},
        ))
    return candidates


def generate_pattern_candidates(graph, patterns, ownership, config):
    """Return initial geometry candidates backed by recognized patterns."""
    candidates = []
    for pattern in sorted(patterns, key=lambda item: (-item.ownership_priority, item.id)):
        if pattern.kind == "fork":
            generated = _fork_candidates(graph, pattern)
        elif pattern.kind == "chain":
            generated = _chain_candidates(graph, pattern, config)
        elif pattern.kind == "join":
            generated = _join_candidates(graph, pattern)
        elif pattern.kind == "fork_join":
            generated = _fork_join_candidates(graph, pattern)
        elif pattern.kind == "attach":
            generated = _attach_candidates(graph, pattern)
        elif pattern.kind == "loop":
            generated = _loop_candidates(graph, pattern)
        else:
            generated = []
        for candidate in generated:
            if set(candidate.positions) == set(range(len(graph.nodes))):
                candidates.append(candidate)
    return tuple(candidates)


def generate_local_pattern_candidates(graph, patterns, base_positions):
    """Generate ordered local candidates on top of an existing full placement."""
    candidates = []
    for pattern in patterns:
        if pattern.kind not in {"fork", "bundle", "spine"}:
            continue
        if pattern.kind == "fork" and pattern.anchor_nodes:
            driver = pattern.anchor_nodes[0]
            nodes = [
                node["id"] for node in graph.nodes
                if node["id"] != driver and driver in node["inputs"]
            ]
        elif pattern.kind == "spine" and pattern.anchor_nodes:
            source = pattern.anchor_nodes[0]
            nodes = [
                node["id"] for node in graph.nodes
                if node["id"] != source and source in node["inputs"]
            ]
        elif pattern.kind == "bundle":
            sources = set(pattern.boundary_nets)
            nodes = [
                node["id"] for node in graph.nodes
                if any(source in sources for source in node["inputs"])
                and node["kind"] not in PORT_KINDS
            ]
        else:
            nodes = [
                node for node in pattern.nodes
                if node in base_positions and graph.nodes[node]["kind"] not in PORT_KINDS
            ]
        nodes = list(dict.fromkeys(nodes))
        if len(nodes) < 3:
            continue
        downstream_y = {}
        for node in nodes:
            ys = [
                base_positions[other["id"]][1]
                for other in graph.nodes
                if node in other["inputs"] and other["id"] in base_positions
            ]
            downstream_y[node] = sum(ys)/len(ys) if ys else base_positions[node][1]
        slots = sorted(base_positions[node][1] for node in nodes)
        ordered = sorted(nodes, key=lambda node: (downstream_y[node], node))
        for name, sequence in (
            (f"{pattern.kind}-sink-order", ordered),
            (f"{pattern.kind}-reverse-sink-order", list(reversed(ordered))),
        ):
            positions = dict(base_positions)
            for node, y in zip(sequence, slots, strict=True):
                positions[node] = positions[node][0], y
            candidates.append(PatternCandidate(
                name,
                pattern.id,
                pattern.kind,
                positions,
                {node: 0 for node in positions},
                "ordered_consumer_slots",
                {
                    "consumer_order": sequence,
                    "downstream_y": {
                        str(node): downstream_y[node] for node in nodes
                    },
                },
            ))
    return tuple(candidates)
