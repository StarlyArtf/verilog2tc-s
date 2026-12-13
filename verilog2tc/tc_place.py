"""
Compact Layered Placer for Turing Complete v16 Custom Components:
  - ASAP topological level assignment (with sequential elements at level 0)
  - Balanced column folding to keep aspect ratio tight and routing short
  - Barycenter Y-ordering within each column to minimize wire crossings
  - Distinct 8x8 macro-cells for all cc_input / cc_output ports (TC custom chip rule)
"""
import math
from bisect import bisect_right
from collections import defaultdict
from statistics import mean

from .tc_search_budget import timed
from .tc_ir import TCNetlist
from .tc_layout_config import LayoutOptions
from .tc_primitives import live_inputs
from .tc_topology import Net, instance_path, repeated_key


def compute_levels(g: TCNetlist) -> list[int]:
    """Compute ASAP topological level for every node (sequential & IO at level 0)."""
    topo = g.topo_order()
    lvl = [0] * len(g.nodes)
    for nid in topo:
        n = g.nodes[nid]
        parents = live_inputs(n)
        if parents:
            lvl[nid] = 1 + max(lvl[s] for s in parents)
    return lvl


@timed("placement")
def place_compact_grid(
    g: TCNetlist,
    cols_target: int | None = None,
    pitch_x: int = 10,
    pitch_y: int = 6,
) -> dict[int, tuple[int, int]]:
    """
    Place all nodes of TCNetlist on a compact 2D grid:
      - cc_input on left column spaced by 8 in Y (distinct 8x8 macro-cells)
      - internal nodes folded across `cols_target` columns sorted by (level, id)
        and Y-ordered by barycenter of already-placed inputs
      - cc_output on right column spaced by 8 in Y (distinct 8x8 macro-cells)
    """
    lvl = compute_levels(g)
    in_nodes = [n["id"] for n in g.nodes if n["kind"] == "cc_input"]
    out_nodes = [n["id"] for n in g.nodes if n["kind"] == "cc_output"]
    mid_nodes = [n["id"] for n in g.nodes if n["kind"] not in ("cc_input", "cc_output")]

    n_mid = len(mid_nodes)
    if cols_target is None:
        if n_mid == 0:
            cols_target = 1
        else:
            cols_target = max(1, min(24, int(round(math.sqrt(n_mid * 1.4)))))

    positions: dict[int, tuple[int, int]] = {}

    left_x = -((cols_target * pitch_x) // 2) - pitch_x
    # Snap left_x to multiple of 8 so cc_input sits cleanly in distinct 8x8 cells
    left_x = (left_x // 8) * 8
    y_in_start = -((max(1, len(in_nodes)) - 1) * 8) // 2
    y_in_start = (y_in_start // 8) * 8
    from .tc_pin_map import pin_plan
    interface = pin_plan(g)
    for idx, nid in enumerate(in_nodes):
        positions[nid] = (left_x, interface.rows[nid] if interface else y_in_start + idx * 8)

    if n_mid > 0:
        mid_nodes.sort(key=lambda nid: (lvl[nid], nid))
        rows_per_col = math.ceil(n_mid / cols_target)
        cols: list[list[int]] = [[] for _ in range(cols_target)]
        for idx, nid in enumerate(mid_nodes):
            c = min(cols_target - 1, idx // rows_per_col)
            cols[c].append(nid)

        start_x = left_x + max(pitch_x, 10) + 2
        for c in range(cols_target):
            nodes_c = cols[c]
            if not nodes_c:
                continue
            if c > 0 or in_nodes:
                def avg_in_y(nid: int) -> float:
                    ys = [positions[i][1] for i in g.nodes[nid]["inputs"] if i in positions]
                    return sum(ys) / len(ys) if ys else 0.0
                nodes_c.sort(key=avg_in_y)
            cx = start_x + c * pitch_x
            y0 = -((len(nodes_c) - 1) * pitch_y) // 2
            for r, nid in enumerate(nodes_c):
                positions[nid] = (cx, y0 + r * pitch_y)
        right_x = start_x + cols_target * pitch_x + 4
    else:
        right_x = left_x + 16

    right_x = ((right_x + 7) // 8) * 8
    y_out_start = -((max(1, len(out_nodes)) - 1) * 8) // 2
    y_out_start = (y_out_start // 8) * 8
    for idx, nid in enumerate(out_nodes):
        positions[nid] = (right_x, interface.rows[nid] if interface else y_out_start + idx * 8)

    return positions


def _crossings(layers: list[list[int]], following: dict) -> int:
    """Count weighted layer crossings with a Fenwick inversion count."""
    result = 0
    for upper, lower in zip(layers, layers[1:]):
        rank = {node: i + 1 for i, node in enumerate(lower)}
        tree = [0] * (len(lower) + 1)
        total = 0
        for source in upper:
            edges = [(rank[target], weight) for target, weight, _ in following[source]]
            for position, weight in edges:
                i, prefix = position, 0
                while i:
                    prefix += tree[i]
                    i -= i & -i
                result += (total - prefix) * weight
            for position, weight in edges:
                total += weight
                while position < len(tree):
                    tree[position] += weight
                    position += position & -position
    return result


def _pair_cost(a: int, b: int, adjacency: dict, rank: dict) -> int:
    ordered = sorted((rank[node], weight) for node, weight, _ in adjacency[b])
    positions = [position for position, _ in ordered]
    prefix = [0]
    for _, weight in ordered:
        prefix.append(prefix[-1] + weight)
    return sum(
        weight * prefix[bisect_right(positions, rank[node] - 1)]
        for node, weight, _ in adjacency[a]
    )


@timed("placement")
def layered_columns(
    graph: TCNetlist, nets: dict[int, Net], options: LayoutOptions, *,
    fold: bool = False,
) -> list[list[int]]:
    """Longest path, shared dummy chains, barycenter sweeps and adjacent swaps."""
    levels = compute_levels(graph)
    last = max(levels, default=0) + 2
    layers: list[list[int]] = [[] for _ in range(last + 1)]
    for n in graph.nodes:
        node = n["id"]
        level = 0 if n["kind"] == "cc_input" else last if n["kind"] == "cc_output" else levels[node] + 1
        levels[node] = level
        layers[level].append(node)

    previous = defaultdict(list)
    following = defaultdict(list)
    dummy = len(graph.nodes)

    def connect(a, b, weight, ay, by):
        following[a].append((b, weight, by))
        previous[b].append((a, weight, ay))

    for net in nets.values():
        driver_level = levels[net.id]
        sinks = [p for p in net.sinks if levels[p.node] > driver_level]
        if not sinks:
            continue
        farthest = max(levels[p.node] for p in sinks)
        chain = {driver_level: net.id}
        for level in range(driver_level + 1, farthest):
            layers[level].append(dummy)
            connect(chain[level - 1], dummy, 2, 0, 0)
            chain[level] = dummy
            dummy += 1
        weight = max(1, 6 // len(sinks))
        for pin in sinks:
            connect(chain[levels[pin.node] - 1], pin.node, weight, 0, pin.offset[1])

    def groups(nodes):
        keys = {}
        for node in nodes:
            if node >= len(graph.nodes):
                continue
            block = repeated_key(graph, node) if options.align_repeated_components else ()
            path = instance_path(graph, node) if options.preserve_hierarchy else ()
            if options.style == "hierarchical" and path:
                keys[node] = ("module", path[0].split("[", 1)[0])
            elif block:
                keys[node] = block
        return keys

    def structural_order(node):
        n = graph.nodes[node]
        if n["kind"] == "static_indexer":
            return n["settings"][0], node
        path = instance_path(graph, node)
        index = path[-1].rpartition("[")[2].removesuffix("]") if path else ""
        return (int(index) if index.isdigit() else node), node

    locked = [groups(layer) for layer in layers]
    # Install ordered structural blocks in the initial candidate as well.
    for i in range(1, last):
        blocks = defaultdict(list)
        for node in layers[i]:
            blocks[locked[i].get(node, ("node", node))].append(node)
        layers[i] = [node for block in blocks.values() for node in sorted(
            block, key=structural_order if len(block) > 1 else None)]

    best = [layer.copy() for layer in layers]
    best_cost = _crossings(layers, following)
    for sweep in range(options.crossing_sweeps):
        forward = sweep % 2 == 0
        ranks = {node: rank for layer in layers for rank, node in enumerate(layer)}
        steps = range(1, last) if forward else range(last - 1, 0, -1)
        adjacency = previous if forward else following
        for i in steps:
            blocks = defaultdict(list)
            for node in layers[i]:
                blocks[locked[i].get(node, ("node", node))].append(node)

            def barycenter(block):
                neighbors = [(ranks[other] + pin_y / 8, weight)
                             for node in block for other, weight, pin_y in adjacency[node]]
                total = sum(w for _, w in neighbors)
                return (sum(y * w for y, w in neighbors) / total if total else mean(ranks[n] for n in block),
                        min(ranks[n] for n in block))

            layers[i] = [n for block in sorted(blocks.values(), key=barycenter) for n in block]
            for j in range(len(layers[i]) - 1):
                a, b = layers[i][j:j + 2]
                if a in locked[i] or b in locked[i]:
                    continue
                current = _pair_cost(a, b, previous, ranks) + _pair_cost(a, b, following, ranks)
                swapped = _pair_cost(b, a, previous, ranks) + _pair_cost(b, a, following, ranks)
                if swapped < current:
                    layers[i][j:j + 2] = [b, a]
            ranks.update({node: j for j, node in enumerate(layers[i])})

        cost = _crossings(layers, following)
        if cost < best_cost:
            best, best_cost = [layer.copy() for layer in layers], cost

    real = [[node for node in layer if node < len(graph.nodes)] for layer in best]
    if not fold:
        return [layer for layer in real if layer]

    # Pack adjacent sparse layers into columns while keeping input/output columns fixed.
    # Wide levels may share a column with a narrow neighboring level only below the row budget.
    limit = max(5, math.ceil(math.sqrt(len(graph.nodes)) * 0.85))
    columns = [real[0]]
    pending = []
    for layer in real[1:-1]:
        if pending and len(pending) + len(layer) > limit:
            columns.append(pending)
            pending = []
        pending.extend(layer)
    columns.extend((pending, real[-1]))
    return [column for column in columns if column]


@timed("refinement")
def refine_columns(
    graph: TCNetlist, nets: dict[int, Net], columns: list[list[int]],
    positions: dict[int, tuple[int, int]], options: LayoutOptions,
) -> list[list[int]] | None:
    """Test local swaps that better line up physically connected pins."""
    if not options.placement_iterations:
        return None
    neighbors = defaultdict(list)
    for net in nets.values():
        if net.feedback:
            continue
        for sink in net.sinks:
            source = net.driver
            sx, sy = positions[source.node]
            tx, ty = positions[sink.node]
            if sx == tx:
                continue
            weight = 1 / max(1, len(net.sinks))
            neighbors[source.node].append((ty + sink.offset[1] - source.offset[1], weight))
            neighbors[sink.node].append((sy + source.offset[1] - sink.offset[1], weight))

    def misalignment(node, y):
        return sum(abs(y - neighbor_y) * weight for neighbor_y, weight in neighbors[node])

    swaps = []
    for column, ids in enumerate(columns):
        for i, (a, b) in enumerate(zip(ids, ids[1:])):
            if any(graph.nodes[node]["kind"] in ("cc_input", "cc_output") for node in (a, b)):
                continue
            if options.align_repeated_components and (repeated_key(graph, a) or repeated_key(graph, b)):
                continue
            if options.preserve_hierarchy and instance_path(graph, a) != instance_path(graph, b):
                continue
            y_a, y_b = positions[a][1], positions[b][1]
            gain = misalignment(a, y_a) + misalignment(b, y_b) - misalignment(a, y_b) - misalignment(b, y_a)
            if gain > 0:
                swaps.append((-gain, column, i))

    if not swaps:
        return None
    result = [ids.copy() for ids in columns]
    moved = set()
    for _, column, i in sorted(swaps):
        a, b = result[column][i:i+2]
        if a in moved or b in moved:
            continue
        result[column][i:i+2] = [b, a]
        moved.update((a, b))
        if len(moved) >= options.placement_iterations * 2:
            break
    return result
