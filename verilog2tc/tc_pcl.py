"""Producer-Consumer Layout (PCL).

Plan producer outputs and their consumer taps before placing component bodies.
Each product chooses direct, local/global trunk, hierarchical tree, or feedback
transport from estimated routing cost rather than fanout alone.
"""
from collections import Counter, defaultdict
from math import isqrt, sqrt
from dataclasses import dataclass
from graphlib import TopologicalSorter
from statistics import median
import time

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
    transports: dict | None = None
    transport_stats: dict | None = None


@dataclass(frozen=True)
class TransportChoice:
    kind: str
    estimated_cost: float
    trunk_rank: int | None
    trunk: tuple[int, int] | None
    clusters: int
    candidates: tuple
    segments: tuple = ()
    incremental_crossings: int = 0
    crossing_pairs: int = 0
    self_cost: float = 0
    cross_cost: float = 0


RANK_PITCH = 8


def _l_segments(start, end):
    sx, sy = start
    ex, ey = end
    if sx == ex or sy == ey:
        return () if start == end else ((sx, sy, ex, ey),)
    first = (sx, sy, ex, sy)
    second = (ex, sy, ex, ey)
    return tuple(segment for segment in (first, second)
                 if segment[0] != segment[2] or segment[1] != segment[3])


def _trunk_segments(driver, sinks, rank):
    tx = rank * RANK_PITCH + RANK_PITCH // 2
    ys = [driver[1], *(sink[1] for sink in sinks)]
    segments = list(_l_segments(driver, (tx, driver[1])))
    if max(ys) > min(ys):
        segments.append((tx, min(ys), tx, max(ys)))
    for sink in sinks:
        segments.extend(_l_segments((tx, sink[1]), (sink[0] * RANK_PITCH, sink[1])))
    return tuple(segments)


def _tree_segments(driver, clusters):
    centers = [
        (round(median(sink[0] for sink in cluster)) * RANK_PITCH,
         round(median(sink[1] for sink in cluster)))
        for cluster in clusters
    ]
    segments = []
    for center, cluster in zip(centers, clusters):
        segments.extend(_l_segments(driver, center))
        for sink in cluster:
            segments.extend(_l_segments(center, (sink[0] * RANK_PITCH, sink[1])))
    return tuple(segments)


def _segment_intersection(first, second):
    ax1, ay1, ax2, ay2 = first
    bx1, by1, bx2, by2 = second
    a_horizontal = ay1 == ay2
    b_horizontal = by1 == by2
    if a_horizontal == b_horizontal:
        return None
    if not a_horizontal:
        first, second = second, first
        ax1, ay1, ax2, ay2 = first
        bx1, by1, bx2, by2 = second
    if (min(ax1, ax2) <= bx1 <= max(ax1, ax2)
            and min(by1, by2) <= ay1 <= max(by1, by2)):
        return bx1, ay1
    return None


def _segments_cross(first, second):
    return _segment_intersection(first, second) is not None


def _normalize_segments(segments):
    """Remove empty/duplicate geometry and merge collinear intervals."""
    groups = defaultdict(list)
    for x1, y1, x2, y2 in segments:
        if (x1, y1) == (x2, y2):
            continue
        if y1 == y2:
            groups[("h", y1)].append(tuple(sorted((x1, x2))))
        elif x1 == x2:
            groups[("v", x1)].append(tuple(sorted((y1, y2))))
        else:
            raise ValueError("Virtual PCL segment is not orthogonal")
    result = []
    for (axis, fixed), intervals in groups.items():
        merged = []
        for low, high in sorted(set(intervals)):
            if merged and low <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], high))
            else:
                merged.append((low, high))
        for low, high in merged:
            result.append(((low, fixed, high, fixed) if axis == "h"
                           else (fixed, low, fixed, high)))
    return tuple(result)


def _pair_intersections(segments, occupied):
    points = defaultdict(set)
    for segment in segments:
        for owner, other in occupied:
            point = _segment_intersection(segment, other)
            if point is not None:
                points[owner].add(point)
    return {owner: len(owner_points) for owner, owner_points in points.items()}


def _cross_penalty(intersections):
    return sum(sqrt(count) for count in intersections.values())


def _consumer_clusters(sinks, gap):
    """Group nearby consumer pins without assuming uniform fanout."""
    ordered = sorted(sinks, key=lambda item: (item[1], item[0], item[2]))
    clusters = []
    for sink in ordered:
        if not clusters:
            clusters.append([sink])
            continue
        previous = clusters[-1][-1]
        if abs(sink[1] - previous[1]) > max(12, 2 * gap) or abs(sink[0] - previous[0]) > 2:
            clusters.append([sink])
        else:
            clusters[-1].append(sink)
    return tuple(tuple(cluster) for cluster in clusters)


def _trunk_cost(driver, sinks, rank, demand, feedback_penalty=0):
    ys = [driver[1], *(sink[1] for sink in sinks)]
    span = max(ys) - min(ys)
    lateral = abs(driver[0] - rank) + sum(abs(sink[0] - rank) for sink in sinks)
    load = sum(demand.get(cut, 0) for cut in {driver[0], *(sink[0] for sink in sinks)})
    return span + lateral + 0.05 * load + feedback_penalty


def _tree_cost(driver, clusters):
    centers = [
        (round(median(sink[0] for sink in cluster)),
         round(median(sink[1] for sink in cluster)))
        for cluster in clusters
    ]
    hub = min(centers, key=lambda point: (
        abs(driver[0] - point[0]) + abs(driver[1] - point[1]), point,
    ))
    cost = abs(driver[0] - hub[0]) + abs(driver[1] - hub[1])
    for center, cluster in zip(centers, clusters):
        cost += abs(center[0] - hub[0]) + abs(center[1] - hub[1])
        cost += sum(
            0.5 * abs(sink[0] - center[0]) + abs(sink[1] - center[1])
            for sink in cluster
        )
        cost += 0.75 * len(cluster)
    return cost


def _choose_transport(product, plan, y, gap, occupied=(), crossing_weight=30):
    driver = (plan.rank[product.driver], y[product.driver] + product.outlet)
    sinks = tuple(
        (plan.rank[node], y[node] + offset, back)
        for node, offset, back in product.taps
    )
    order = ("direct", "local_trunk", "global_trunk", "hierarchical_tree", "feedback_loop")
    costs = dict.fromkeys(order)
    trunks = {}
    preferred_ranks = {}
    clusters = _consumer_clusters(sinks, gap)
    feedback = [sink for sink in sinks if sink[2]]
    forward = [sink for sink in sinks if not sink[2]]
    forward_ranks = [sink[0] for sink in forward] or [sink[0] for sink in sinks]
    forward_reference = min(forward_ranks)
    back_span = (max(abs(sink[0] - forward_reference) for sink in feedback)
                 if feedback else 0)
    feedback_penalty = max(0, back_span - 2) * 0.45
    available_ranks = set(plan.rank.values())

    def previous_rank(rank):
        earlier = [other for other in available_ranks if other < rank]
        return max(earlier) if earlier else rank

    if len(sinks) == 1:
        sink = sinks[0]
        costs["direct"] = abs(driver[0] - sink[0]) + abs(driver[1] - sink[1])

    if len(sinks) >= 2:
        ranks = [sink[0] for sink in sinks]
        ys = [sink[1] for sink in sinks]
        forward_ranks = [sink[0] for sink in forward] or ranks
        local_rank = min(forward_ranks)
        local_span = max(ys) - min(ys)
        if len(clusters) == 1 and local_span <= max(24, 5 * gap):
            costs["local_trunk"] = _trunk_cost(
                driver, sinks, local_rank, plan.demand, feedback_penalty,
            ) + 1
            trunks["local_trunk"] = (driver[0], previous_rank(min(forward_ranks)))
        preferred_ranks["local_trunk"] = local_rank

        global_rank = min(
            set(forward_ranks),
            key=lambda rank: _trunk_cost(
                driver, sinks, rank, plan.demand, feedback_penalty,
            ),
        )
        costs["global_trunk"] = _trunk_cost(
            driver, sinks, global_rank, plan.demand, feedback_penalty,
        ) + 2
        trunks["global_trunk"] = (driver[0], global_rank)
        preferred_ranks["global_trunk"] = global_rank

        if len(clusters) >= 2 and len(sinks) >= 4:
            costs["hierarchical_tree"] = _tree_cost(driver, clusters) + 2

        all_feedback = feedback and not forward
        if feedback and (all_feedback or back_span >= 3):
            if all_feedback:
                earlier = [rank for rank in set(plan.rank.values()) if rank < min(ranks)]
                feedback_rank = max(earlier) if earlier else min(ranks)
            else:
                feedback_rank = min(forward_ranks)
            feedback_cost = _trunk_cost(
                driver, sinks, feedback_rank, plan.demand,
            )
            costs["feedback_loop"] = (
                0.75 * feedback_cost if all_feedback
                else feedback_cost + 0.25 * back_span + 1
            )
            trunks["feedback_loop"] = (
                feedback_rank, previous_rank(min(ranks)),
            )
            preferred_ranks["feedback_loop"] = feedback_rank

    candidate_segments = {}
    candidate_intersections = {}
    candidate_crossings = {}
    if costs["direct"] is not None:
        candidate_segments["direct"] = _l_segments(
            driver, (sinks[0][0] * RANK_PITCH, sinks[0][1]),
        )
    for kind in ("local_trunk", "global_trunk", "feedback_loop"):
        if costs[kind] is not None:
            candidate_segments[kind] = _trunk_segments(
                driver, sinks, preferred_ranks[kind],
            )
    if costs["hierarchical_tree"] is not None:
        candidate_segments["hierarchical_tree"] = _tree_segments(driver, clusters)
    self_costs = dict(costs)
    for kind, segments in candidate_segments.items():
        candidate_segments[kind] = _normalize_segments(segments)
        intersections = _pair_intersections(
            candidate_segments[kind], occupied,
        )
        candidate_intersections[kind] = intersections
        candidate_crossings[kind] = sum(intersections.values())
        costs[kind] += crossing_weight * _cross_penalty(intersections)

    candidates = tuple((kind, costs[kind]) for kind in order)
    valid = [(cost, index, kind) for index, (kind, cost) in enumerate(candidates)
             if cost is not None]
    if not valid:
        raise RuntimeError(f"PCL found no transport for product {product.source}")
    cost, _, kind = min(valid)
    intersections = candidate_intersections.get(kind, {})
    return TransportChoice(
        kind, round(cost, 6), trunks.get(kind, (None, None))[0],
        trunks.get(kind), len(clusters), candidates,
        candidate_segments.get(kind, ()), candidate_crossings.get(kind, 0),
        len(intersections), round(self_costs.get(kind, 0), 6),
        round(crossing_weight * _cross_penalty(intersections), 6),
    )


def _select_transports(plan, y, gap, crossing_weight=30, max_rounds=3):
    started = time.perf_counter()

    def priority(product):
        projections = [y[product.driver] + product.outlet]
        projections.extend(y[node] + offset for node, offset, _ in product.taps)
        return -len(product.taps), -(max(projections) - min(projections)), product.source

    def pair_key(first, second):
        return tuple(sorted((first, second)))

    ordered = sorted(plan.products, key=priority)
    occupied = []
    choices = {}
    pair_counts = defaultdict(int)

    def record_pairs(source, segments):
        intersections = _pair_intersections(segments, occupied)
        for owner, count in intersections.items():
            pair_counts[pair_key(source, owner)] += count
        return intersections

    def global_cost():
        return (sum(choice.self_cost for choice in choices.values())
                + crossing_weight * sum(sqrt(count) for count in pair_counts.values()))

    for product in ordered:
        choice = _choose_transport(
            product, plan, y, gap, occupied=occupied, crossing_weight=crossing_weight,
        )
        choices[product.source] = choice
        record_pairs(product.source, choice.segments)
        occupied.extend((product.source, segment) for segment in choice.segments)

    initial_cost = global_cost()
    rounds = []
    for _ in range(max_rounds):
        before = global_cost()
        changes = 0
        for product in ordered:
            source = product.source
            old = choices[source]
            own_pairs = {
                key: count for key, count in pair_counts.items() if source in key
            }
            old_cross = crossing_weight * sum(sqrt(count) for count in own_pairs.values())
            old_total = old.self_cost + old_cross
            for key in own_pairs:
                del pair_counts[key]
            occupied = [entry for entry in occupied if entry[0] != source]

            candidate = _choose_transport(
                product, plan, y, gap, occupied=occupied,
                crossing_weight=crossing_weight,
            )
            if (candidate.estimated_cost + 1e-9 < old_total
                    and (candidate.kind != old.kind or candidate.segments != old.segments)):
                choice = candidate
                changes += 1
            else:
                choice = old
            choices[source] = choice
            record_pairs(source, choice.segments)
            occupied.extend((source, segment) for segment in choice.segments)
        after = global_cost()
        rounds.append({
            "modifications": changes,
            "global_cost": round(after, 6),
            "delta": round(after - before, 6),
        })
        if not changes:
            break

    selected = list(choices.values())
    stats = {
        "initial_global_cost": round(initial_cost, 6),
        "global_cost": round(global_cost(), 6),
        "virtual_crossings": sum(pair_counts.values()),
        "virtual_crossing_pairs": len(pair_counts),
        "rounds": rounds,
        "tree_selected": sum(choice.kind == "hierarchical_tree" for choice in selected),
        "virtual_seconds": round(time.perf_counter() - started, 6),
    }
    return choices, stats


def _physical_pin_points(graph, nets, product, positions, rotations):
    source = graph.nodes[product.source]
    source_shape = footprint(
        source["kind"], positions[product.source], rotations[product.source],
    )
    if source_shape.output is None:
        return None, ()
    sinks = []
    net = nets[product.source]
    for sink in net.sinks:
        shape = footprint(
            graph.nodes[sink.node]["kind"], positions[sink.node], rotations[sink.node],
        )
        sinks.append((shape.inputs[sink.index], sink.node))
    return source_shape.output, tuple(sinks)


def _physical_clusters(sinks, gap):
    ordered = sorted(sinks, key=lambda item: (item[0][1], item[0][0], item[1]))
    clusters = []
    for sink in ordered:
        if not clusters:
            clusters.append([sink])
            continue
        previous = clusters[-1][-1][0]
        point = sink[0]
        if abs(point[1] - previous[1]) > max(12, 2 * gap):
            clusters.append([sink])
        else:
            clusters[-1].append(sink)
    return tuple(tuple(cluster) for cluster in clusters)


def _cluster_center(cluster):
    return tuple(round(median(p[axis] for p, _ in cluster)) for axis in (0, 1))


def configure_trees(router, sources, gap, horizontal=False):
    """Use the physical prediction's clusters, in unrotated coordinates."""
    for source in sources:
        pins = {}
        for sink in router.nets[source].sinks:
            point = router.footprints[sink.node].inputs[sink.index]
            key = (point[1], -point[0]) if horizontal else point
            pins[key] = point
        clusters = _physical_clusters([(key, i) for i, key in enumerate(pins)], gap)
        if len(clusters) < 2:
            continue
        groups = []
        for cluster in clusters:
            cx, cy = _cluster_center(cluster)
            ordered = sorted(cluster, key=lambda item: (
                abs(item[0][0]-cx) + abs(item[0][1]-cy), item[0]))
            groups.append(tuple(pins[p] for p, _ in ordered))
        router.cluster_plans[source] = tuple(groups)


def shifted_guides(trace, offset):
    """Move reserved lanes with the logic, preserving disjoint lane intervals."""
    dx, dy = offset
    for src, (kind, vertical, coordinate, start, end) in trace["trunk_guides"].items():
        normal, along = (dx, dy) if vertical else (dy, dx)
        yield SchematicTrack(src, kind, vertical, coordinate + normal,
                             start + along, end + along, ())


def record_routes(trace, router):
    """Report actual detailed routing, including failed guides and fallbacks."""
    trace["routed_trunks"] = sorted(router.guided_spans)
    trace["routed_clusters"] = dict(router.routed_clusters)
    for item in trace["products"]:
        net = item["source"]
        kind = item["planned_transport"]
        if kind == "hierarchical_tree":
            if net not in router.routed_clusters:
                kind = "branch_fallback"
        elif kind != "direct" and net not in router.guided_spans:
            kind = "branch_fallback"
        item["transport_applied"] = kind
    trace["transport_counts"] = dict(Counter(p["transport_applied"] for p in trace["products"]))
    stats = trace["transport_prediction"]
    stats["tree_applied"] = len(router.routed_clusters)
    stats["routing_diagnostics"] = router.diagnostics()


def _physical_segments(choice, driver, sinks, trunk_x, gap):
    points = [sink[0] for sink in sinks]
    if choice.kind == "direct":
        return _normalize_segments(_l_segments(driver, points[0]))
    if choice.kind == "hierarchical_tree":
        clusters = _physical_clusters(sinks, gap)
        centers = [_cluster_center(cluster) for cluster in clusters]
        segments = []
        for center, cluster in zip(centers, clusters):
            segments.extend(_l_segments(driver, center))
            for point, _ in cluster:
                segments.extend(_l_segments(center, point))
        return _normalize_segments(segments)

    if trunk_x is None:
        trunk_x = round(median(point[0] for point in points))
    segments = list(_l_segments(driver, (trunk_x, driver[1])))
    ys = [driver[1], *(point[1] for point in points)]
    if max(ys) > min(ys):
        segments.append((trunk_x, min(ys), trunk_x, max(ys)))
    for point in points:
        segments.extend(_l_segments((trunk_x, point[1]), point))
    return _normalize_segments(segments)


def _body_cells(graph, positions, rotations):
    bodies = {}
    for node, shape in enumerate(
        footprint(item["kind"], positions[item["id"]], rotations[item["id"]])
        for item in graph.nodes
    ):
        for point in shape.body:
            bodies[point] = node
    return bodies


def _segment_obstacles(segments, bodies):
    owners = set()
    for x1, y1, x2, y2 in segments:
        if y1 == y2:
            for x in range(min(x1, x2) + 1, max(x1, x2)):
                owner = bodies.get((x, y1))
                if owner is not None:
                    owners.add(owner)
        else:
            for y in range(min(y1, y2) + 1, max(y1, y2)):
                owner = bodies.get((x1, y))
                if owner is not None:
                    owners.add(owner)
    return len(owners)


def _geometry_pair_count(first, second):
    # Normalized segments are increasing. Count distinct coordinates, including
    # multiple crossings of the same pair, without exhausting a generator.
    points = set()
    for x, y, u, v in first:
        if y == v:
            for a, b, c, d in second:
                if a == c and x <= a <= u and b <= y <= d:
                    points.add((a, y))
        else:
            for a, b, c, d in second:
                if b == d and a <= x <= c and y <= b <= v:
                    points.add((x, b))
    return len(points)


def _v1_metrics(graph, nets, products, choices, positions, rotations, trunk_x, gap,
                crossing_weight):
    segments = {}
    obstacles = 0
    bodies = _body_cells(graph, positions, rotations)
    for product in products:
        driver, sinks = _physical_pin_points(
            graph, nets, product, positions, rotations,
        )
        if driver is None or not sinks:
            segments[product.source] = ()
            continue
        item = _physical_segments(
            choices[product.source], driver, sinks,
            trunk_x.get(product.source), gap,
        )
        segments[product.source] = item
        obstacles += _segment_obstacles(item, bodies)

    sources = sorted(segments)
    pair_counts = {}
    for index, source in enumerate(sources):
        for other in sources[index + 1:]:
            count = _geometry_pair_count(segments[source], segments[other])
            if count:
                pair_counts[source, other] = count
    length = sum(
        abs(x2 - x1) + abs(y2 - y1)
        for net_segments in segments.values()
        for x1, y1, x2, y2 in net_segments
    )
    cost = (length + crossing_weight * sum(sqrt(count) for count in pair_counts.values())
            + 4 * obstacles)
    return {
        "cost": cost,
        "length": length,
        "crossings": sum(pair_counts.values()),
        "crossing_pairs": len(pair_counts),
        "obstacles": obstacles,
        "segments": segments,
    }


def _v1_refine_order(graph, nets, plan, choices, y, positions, rotations,
                     trunk_x, gap, banks, crossing_weight, max_rounds=1):
    started = time.perf_counter()
    bank_members = {node for bank in banks for node in bank}
    from .tc_pin_map import pin_plan
    if interface := pin_plan(graph):
        bank_members.update(interface.rows)
    incident = defaultdict(set)
    for product in plan.products:
        incident[product.driver].add(product.source)
        for node, _, _ in product.taps:
            incident[node].add(product.source)

    initial = _v1_metrics(
        graph, nets, plan.products, choices, positions, rotations,
        trunk_x, gap, crossing_weight,
    )
    current = initial["cost"]
    obstacles = initial["obstacles"]
    products = {item.source: item for item in plan.products}
    changes = 0
    rounds = []
    by_rank = defaultdict(list)
    for node, rank in plan.rank.items():
        by_rank[rank].append(node)
    for _ in range(max_rounds):
        round_changes = 0
        for rank in sorted(by_rank):
            stage = sorted(by_rank[rank], key=lambda node: (y[node], node))
            for left, right in zip(stage, stage[1:]):
                if left in bank_members or right in bank_members:
                    continue
                lbox, rbox = plan.boxes[left], plan.boxes[right]
                if lbox[3] - lbox[1] != rbox[3] - rbox[1]:
                    continue
                affected = incident[left] | incident[right]
                if not affected:
                    continue
                old_positions = dict(positions)
                dy_left = y[right] - y[left]
                dy_right = y[left] - y[right]
                for part, _ in plan.members[left].items():
                    x, old_y = positions[part]
                    positions[part] = (x, old_y + dy_left)
                for part, _ in plan.members[right].items():
                    x, old_y = positions[part]
                    positions[part] = (x, old_y + dy_right)

                old_segments = initial["segments"]
                candidate_segments = {}
                bodies = _body_cells(graph, positions, rotations)
                for source in affected:
                    product = products[source]
                    driver, sinks = _physical_pin_points(
                        graph, nets, product, positions, rotations,
                    )
                    candidate_segments[source] = (
                        () if driver is None or not sinks else
                        _physical_segments(
                            choices[source], driver, sinks,
                            trunk_x.get(source), gap,
                        )
                    )
                affected_pairs = {
                    tuple(sorted((source, other)))
                    for source in affected for other in old_segments if other != source
                }
                old_cross = sum(
                    sqrt(_geometry_pair_count(
                        old_segments[a], old_segments[b],
                    ))
                    for a, b in affected_pairs
                )
                new_cross = sum(
                    sqrt(_geometry_pair_count(
                        candidate_segments.get(a, old_segments[a]),
                        candidate_segments.get(b, old_segments[b]),
                    ))
                    for a, b in affected_pairs
                )
                old_length = sum(
                    abs(x2 - x1) + abs(y2 - y1)
                    for source in affected for x1, y1, x2, y2 in old_segments[source]
                )
                new_length = sum(
                    abs(x2 - x1) + abs(y2 - y1)
                    for source in affected for x1, y1, x2, y2 in candidate_segments[source]
                )
                # Moving a body can change even non-incident nets. Compare
                # the entire proposed occupancy against the last accepted one.
                new_obstacles = sum(
                    _segment_obstacles(candidate_segments.get(src, segments), bodies)
                    for src, segments in old_segments.items()
                )
                delta = ((new_length - old_length)
                         + crossing_weight * (new_cross - old_cross)
                         + 4 * (new_obstacles - obstacles))
                if delta < -1e-9:
                    y[left], y[right] = y[right], y[left]
                    for source, segment in candidate_segments.items():
                        old_segments[source] = segment
                    current += delta
                    obstacles = new_obstacles
                    changes += 1
                    round_changes += 1
                else:
                    positions.clear()
                    positions.update(old_positions)
        rounds.append({
            "modifications": round_changes,
            "cost": round(current, 6),
        })
        if not round_changes:
            break

    final = _v1_metrics(
        graph, nets, plan.products, choices, positions, rotations,
        trunk_x, gap, crossing_weight,
    )
    if abs(current - final["cost"]) > 2e-6:
        raise AssertionError(f"V1 incremental cost {current} != recomputed {final['cost']}")
    return y, positions, {
        "initial_cost": round(initial["cost"], 6),
        "global_cost": round(final["cost"], 6),
        "modifications": changes,
        "rounds": rounds,
        "virtual_crossings": final["crossings"],
        "virtual_crossing_pairs": final["crossing_pairs"],
        "obstacles": final["obstacles"],
        "seconds": round(time.perf_counter() - started, 6),
    }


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
    # A fetch can feed the address of another asynchronous port on the
    # same RAM. Contracting those distinct ports creates a scheduling cycle
    # even after clocked feedback has been removed. Cut only read taps
    # in the residual SCC for placement. Physical nets remain intact.
    def clocked(src, dst, pin):
        return (src in cycle and cycle[src] == cycle.get(dst)
                and latched_input(graph.nodes[pin.node], pin.index))

    residual = {}
    if cycle and any(n["kind"] == "sram_bank" and n["settings"][1] > 1 for n in graph.nodes):
        forward_edges = [[] for _ in graph.nodes]
        for src, net in nets.items():
            u = unit[parts[src]]
            for pin in net.sinks:
                v = unit[parts[pin.node]]
                if not clocked(u, v, pin):
                    forward_edges[u].append(v)
        residual = {i: group for group, nodes in enumerate(strongly_connected(forward_edges))
                    for i in nodes}
    if residual:
        graph.topo_order()  # Reject real combinational cycles before cutting taps.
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
            u, v = unit[driver], unit[dst]
            back = clocked(u, v, p) or (
                u in residual and residual[u] == residual.get(v)
                and graph.nodes[p.node]["kind"] == "sram_read")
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
    from .tc_pin_map import pin_plan
    interface = pin_plan(graph)
    y = dict(interface.rows) if interface else {}
    if interface:
        stages = [[i for i in stage if i not in io] for stage in stages]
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


def ram_clearance(graph, positions, gap=3):
    """Keep through routes off RAM edges. Leave port rows open for pin escapes."""
    blocked = set()
    for node in graph.nodes:
        kind = node["kind"]
        if kind not in ("sram", "sram_bank"):
            continue
        x, y = positions[node["id"]]
        reads, writes = (1, 1) if kind == "sram" else node["settings"][1:3]
        top = -8 - 2*reads - 3*writes
        for dy in range(top-gap, 9+gap):
            for dx in range(-14-gap, 15+gap):
                if top <= dy < -8 and dx < -14:
                    continue  # enable, address and data inputs
                if top <= dy < top + 2*reads and dx > 14 and (dy-top) % 2 == 0:
                    continue  # load output
                if not (-14 <= dx <= 14 and top <= dy <= 8):
                    blocked.add((x+dx, y+dy))
    return blocked


def route_products(graph, nets, config, plan, variant, transport_policy="cost", *,
                   ignore_bodies=False):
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
    plan.transports, plan.transport_stats = _select_transports(
        plan, y, gap, crossing_weight=config.routing.weights.crossing,
    )
    selected_trunks = {
        source: transport.trunk
        for source, transport in plan.transports.items()
        if transport.trunk is not None
    }
    if transport_policy == "cost":
        plan.trunks = selected_trunks
    # Rotate the entire signal field only when its native devices allow it.
    from .tc_pin_map import pin_plan
    interface = pin_plan(graph)
    horizontal = (not interface and variant % 2 and config.placement.allow_rotations
                  and not any(n["kind"].startswith("sram") for n in graph.nodes))
    rot = int(horizontal)

    def assign_lanes():
        # Interval-color the shared product spans. Direct products need no lane.
        lanes_ = defaultdict(Tracks)
        assignments_ = {}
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
            band = lanes_[rank]
            lane = band.available(lo, hi)
            band.reserve(lane, lo, hi)
            assignments_[product.source] = (rank, lane, lo, hi)
        return lanes_, assignments_

    def build_positions():
        x_ = {}
        origins_ = {}
        cursor_ = 0
        for rank, stage in zip(ranks, stages):
            clearance = clearances[rank]
            axis = cursor_ - min(plan.boxes[i][0] for i in stage)
            x_.update(dict.fromkeys(stage, axis))
            right = axis + max(plan.boxes[i][2] for i in stage)
            origins_[rank] = right + clearance
            cursor_ = (origins_[rank]
                       + max(0, len(lanes[rank].lanes)-1)*pitch + clearance)
        positions_ = {
            part: transform((x_[i]+dx, y[i]+dy), (0, 0), rot)
            for i, members in plan.members.items()
            for part, (dx, dy) in members.items()
        }
        if interface:
            # Boundary ranks can also contain logic. Keep the ports outside
            # its full footprint, including pin offsets of grouped devices.
            left, right = min(x_.values()), max(x_.values())
            for i, x in x_.items():
                if i not in interface.rows:
                    left = min(left, x + plan.boxes[i][0] - 7)
                    right = max(right, x + plan.boxes[i][2] + 7)
            interface.place(positions_, limits=(left, right), y_origin=0)
        return positions_, origins_

    lanes, assignments = assign_lanes()
    positions, origins = build_positions()
    if transport_policy == "cost" and not rot:
        trunk_x = {
            source: origins[rank] + lane*pitch
            for source, (rank, lane, _, _) in assignments.items()
        }
        y, positions, v1 = _v1_refine_order(
            graph, nets, plan, plan.transports, y, positions,
            dict.fromkeys(positions, rot), trunk_x, gap, plan.banks,
            config.routing.weights.crossing, max_rounds=1,
        )
        plan.transport_stats["v1"] = v1
        lanes, assignments = assign_lanes()
        positions, origins = build_positions()
    else:
        plan.transport_stats["v1"] = {
            "status": "skipped_rotated" if rot else "legacy_policy",
        }
    rotations = dict.fromkeys(positions, rot)
    tracks = {}
    for src, (rank, lane, lo, hi) in assignments.items():
        coordinate = origins[rank]+lane*pitch
        start, end = (-hi, -lo) if horizontal else (lo, hi)
        kind = "PCL Fanout" if len(nets[src].sinks) >= HIGH_FANOUT else "Shared Trunk"
        tracks[src] = SchematicTrack(src, kind, not horizontal, coordinate,
                                     start, end, ())
    router = MazeRouter(graph, positions, config=config, nets=nets, rotations=rotations,
                        tracks=tracks, ignore_bodies=ignore_bodies)
    if not ignore_bodies:
        router.body.update(ram_clearance(graph, positions) - router.pin_net.keys())
    if transport_policy == "cost":
        configure_trees(router, [src for src, t in plan.transports.items()
                                 if t.kind == "hierarchical_tree"], gap, horizontal)
    routing_started = time.perf_counter()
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
    router.refine_schematic_routes(2, net_ids=set(nets)-set(tracks)-set(router.cluster_plans))
    plan.transport_stats["routing_seconds"] = round(
        time.perf_counter() - routing_started, 6,
    )
    plan.transport_stats["routing_diagnostics"] = router.diagnostics()
    applied = {
        product.source: (
            plan.transports[product.source].kind if transport_policy == "cost"
            else "legacy_trunk" if product.source in plan.trunks else "direct"
        )
        for product in plan.products
    }
    plan.transport_stats["applied_transport_policy"] = transport_policy
    trace = {
        "spacing": {"component_gap": gap, "clearance": clearances, "cut_demand": plan.demand,
                    "congestion_extra": dict(plan.pressure)},
        "register_banks": list(plan.banks),
        "direction": "down" if horizontal else "right",
        "stages": [sorted(stage, key=y.get) for stage in stages],
        "shared_products": sorted(plan.trunks),
        "routed_trunks": sorted(router.guided_spans),
        "trunk_guides": {src: (t.kind, t.vertical, t.coordinate, t.start, t.end)
                         for src, t in tracks.items()},
        "transport_policy": transport_policy,
        "transport_prediction": dict(plan.transport_stats),
        "products": [
            {"source": p.source, "producer": p.driver, "consumers": [
                {"block": n, "input_offset": dy, "feedback": back}
                for n, dy, back in p.taps],
             "transport": plan.transports[p.source].kind,
             "planned_transport": applied[p.source],
             "transport_cost": plan.transports[p.source].estimated_cost,
             "transport_crossings": plan.transports[p.source].incremental_crossings,
             "transport_clusters": plan.transports[p.source].clusters,
             "transport_candidates": {
                 kind: cost for kind, cost in plan.transports[p.source].candidates
             },
             "trunk_rank": plan.transports[p.source].trunk_rank,
             "trunk_stage": assignments[p.source][0] if p.source in assignments else None,
             "lane": assignments[p.source][1] if p.source in assignments else None}
            for p in plan.products
        ],
    }
    if interface:
        trace["pin_lock"] = {"phase": "before_routing", "reserved": sorted(tracks), "blocked": []}
    record_routes(trace, router)
    return positions, router.export_wires(), rotations, trace
