"""Versioned planning/physical skeleton evidence from the actual readback."""

from collections import Counter, deque
from dataclasses import asdict
from hashlib import sha256
import json

from .tc_layout_quality import _net_geometries


def _edge(a, b):
    return tuple(sorted((a, b)))


def _span(start, end):
    x, y = start
    u, v = end
    if x != u and y != v:
        return ()
    dx, dy = (u > x)-(u < x), (v > y)-(v < y)
    points = [(x+i*dx, y+i*dy) for i in range(abs(u-x)+abs(v-y)+1)]
    return tuple(_edge(a, b) for a, b in zip(points, points[1:]))


def shared_paths(geometry):
    """Keep evidence of the particular receivers that reuse each real edge."""
    parents = {geometry.driver: None}
    queue = deque([geometry.driver])
    while queue:
        point = queue.popleft()
        for neighbor in sorted(geometry.adjacency.get(point, ())):
            if neighbor not in parents:
                parents[neighbor] = point
                queue.append(neighbor)
    uses = Counter()
    for sink in set(geometry.sinks):
        if sink not in parents:
            return {}, False
        while (upstream := parents[sink]) is not None:
            uses[_edge(sink, upstream)] += 1
            sink = upstream
    return uses, bool(geometry.sinks)


def verify_skeleton(geometry, planned):
    uses, connected = shared_paths(geometry)
    edges = _span(*planned) if planned else ()
    support = sum(uses[edge] >= 2 for edge in edges)
    union_support = sum(uses[edge] >= 2 for edge in uses)
    return {
        "all_consumers_connected": connected,
        "actual_driver": geometry.driver,
        "actual_consumers": geometry.sinks,
        "planned_support_edges": support,
        "shared_route_edges": union_support,
        "geometric_retention_ratio": sum(edge in geometry.edges for edge in edges)/len(edges) if edges else None,
        "readback_verified": bool(connected and edges and support >= 2 and
                                  all(uses[edge] >= 1 for edge in edges)),
    }


def lifecycle(graph, board, plans, *, placement_used=(), attempts=(), previous=()):
    actual = _net_geometries(graph, board)
    prior = {item["net_id"]: item for item in previous}
    by_net = {item["net"]: item for item in attempts}
    records = []
    for plan in plans:
        rail = asdict(plan) if not isinstance(plan, dict) else plan
        net = rail["net_id"]
        parent = prior.get(net)
        identity = sha256(json.dumps(rail, sort_keys=True).encode()).hexdigest()[:12]
        track = by_net.get(net)
        states = ["PROPOSED"]
        if net in placement_used:
            states.append("PLACEMENT_USED")
        if track and track.get("assigned", True):
            states.append("TRACK_ASSIGNED")
        if track and track.get("access_count", 0):
            states.append("ACCESS_ASSIGNED")
        if track and track.get("actual"):
            states.append("ROUTE_COMMITTED")
        span = track.get("retained_span") if track else None
        if span is None and track is not None:
            span = (track["start"], track["end"])
        if span is None:
            lane = rail["lane"]
            span = (tuple((lane, end) if rail["vertical"] else (end, lane))
                    for end in (rail["start"],rail["end"]))
        proof = verify_skeleton(actual[net], tuple(tuple(point) for point in span))
        if len(set(actual[net].sinks)) < 2 or rail["kind"] == "LOCAL_BRANCH":
            terminal = "NOT_REQUIRED"
        elif proof["readback_verified"] and "ROUTE_COMMITTED" in states:
            terminal = "READBACK_VERIFIED"
        elif proof["shared_route_edges"] >= 2:
            terminal = "REPLACED"
        else:
            terminal = "FALLBACK" if track else "REJECTED"
        states.append(terminal)
        records.append({
            "skeleton_id": f"{net}:{identity}",
            "previous_version": parent["skeleton_id"] if parent and parent["skeleton_id"] != f"{net}:{identity}" else
                                parent.get("previous_version") if parent else None,
            "net_id": net, "scope_id": rail["scope"], "planning_geometry": rail,
            "track": track, "state": terminal, "history": states, "readback": proof,
            "reason": track.get("reason") if track else "no_explicit_parent_track_attempt",
        })
    return records


def lifecycle_metrics(records):
    counts = Counter(state.lower() for record in records for state in record["history"])
    eligible = [record for record in records if record["state"] != "NOT_REQUIRED"]
    return {
        **{f"skeleton_{state}_count": counts[state] for state in (
            "proposed", "placement_used", "track_assigned", "access_assigned", "route_committed",
            "readback_verified", "replaced", "rejected", "fallback", "not_required",
        )},
        "planning_usage_ratio": counts["placement_used"]/len(records) if records else None,
        "physical_realization_ratio": counts["readback_verified"]/len(eligible) if eligible else None,
        "physical_connectivity_retention_ratio": (
            sum(record["readback"]["shared_route_edges"] >= 2 for record in eligible)/len(eligible)
            if eligible else None
        ),
    }
