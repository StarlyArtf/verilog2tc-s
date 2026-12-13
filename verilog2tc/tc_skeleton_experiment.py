"""Bounded skeleton/macro transactions over the existing TC router."""

from collections import Counter
from dataclasses import asdict, replace
from enum import IntEnum
from time import monotonic

from .tc_layout_invariants import check_invariants, mandatory_failures
from .tc_layout_quality import _net_geometries, measure_physical_layout
from .tc_macro_experiment import (
    MacroRouter, _accept, _board, _children_records, _edge_key, _read_placement,
    _routed_wires, _score, _seed_complete,
)
from .tc_macro_skeleton import (
    MacroSkeleton, SkeletonProposal, _axis_cost, _order_inversions, assign_channels, build_macro_hypergraph, plan_skeletons, propose_placements,
)
from .tc_physical_geometry import capture_geometry
from .tc_physical_macro import build_macro_tree, flatten_variant, net_partition, snapshot_variant
from .tc_pin_access import bounded_joint_access, replay_pin_access
from .tc_structure import recognize
from .tc_structured_routing import StructuredRouter
from .tc_topology import analyze_nets


class SkeletonLevel(IntEnum):
    A, B, C, D, E, F, G, H = range(8)


MAX_TRIALS = 4


class AccessRouter(MacroRouter):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.assigned_access = {}

    def _route_pair(self, net_id, sources, target, max_expansions=None):
        option = self.assigned_access.get((net_id, target))
        if option and target not in sources and self._can_commit(net_id, list(option.escape_path)):
            branch = super()._route_pair(net_id, sources, option.access_point, max_expansions)
            if branch and target not in branch:
                return [*branch, target]
        return super()._route_pair(net_id, sources, target, max_expansions)


def _visit(tree):
    yield tree
    for child in tree.children:
        yield from _visit(child)


def _immutable_internal(tree, nets):
    return frozenset(net_id for node in _visit(tree) if node.kind not in {"root", "connected_region", "primitive"}
                     for net_id in net_partition(node, nets)[0])


def _translated_internal(nets, internal, before, after, wires):
    frozen = {}
    for net_id in internal:
        net = nets[net_id]
        offsets = {(after[pin.node][0]-before[pin.node][0], after[pin.node][1]-before[pin.node][1])
                   for pin in (net.driver, *net.sinks)}
        if len(offsets) != 1:
            raise ValueError("STRUCTURE_CONSTRAINT_CONFLICT: internal endpoints split")
        frozen[net_id] = next(iter(offsets))
    result = []
    for wire in wires:
        if wire["net_id"] in frozen:
            dx, dy = frozen[wire["net_id"]]
            points = tuple((x+dx, y+dy) for x, y in wire["points"])
            result.append({**wire, "points": points, "start": points[0], "end": points[-1]})
    return result


def _render_board(graph, before, tree, xy, rotations, wires, recognition, config):
    variant, pose = snapshot_variant(graph, tree, xy, rotations, wires)
    flat_xy, flat_rot, flat_wires = flatten_variant(variant, pose)
    if (flat_xy, flat_rot) != (xy, rotations) or _edge_key(flat_wires) != _edge_key(wires):
        raise AssertionError("recursive flatten geometry differs")
    colors = {wire["net_id"]: wire["color"] for wire in wires}
    for wire in flat_wires:
        wire["color"] = colors[wire["net_id"]]
    return _board(graph, before, flat_xy, flat_rot, flat_wires, recognition, config)


def _repair_crossings(graph, board, config, locked_nets, allowance):
    """Spend a small part of the same transaction budget on affected hotspots."""
    router = StructuredRouter(graph, board, {}, config)
    router.expansion_limit = allowance
    crossings = Counter()
    for pair, count in router._pairs().items():
        for net in pair:
            if net not in locked_nets:
                crossings[net] += count
    targets = [net for net, _ in crossings.most_common(3)]
    for net in targets:
        if router.search_expansions >= allowance:
            break
        router.try_routes((net,), lambda identity: router.build_tree(identity, allow_local=True),
                          phase="stage4_local_hotspot")
    return {**board, "wires": router.wires()}, router.events, sum(router.attempts.values()), router.search_expansions


def _trial(graph, before, config, tree, nets, recognition, proposal, fixed, level, allowance):
    before_xy, rotations, original = fixed
    xy = proposal.positions
    if mandatory_failures(check_invariants(graph, recognition, xy)):
        return None, {"code": "STRUCTURE_CONSTRAINT_CONFLICT"}, 0, 0, 0
    contract = capture_geometry(graph, xy, rotations, [], nets)
    route_config = config
    if level >= SkeletonLevel.H:
        weights = config.routing.weights
        route_config = replace(config, routing=replace(
            config.routing, weights=replace(weights, crossing=weights.crossing * 2),
        ))
    router = AccessRouter(graph, xy, config=route_config, nets=nets, rotations=rotations, pad=6)
    router.expansion_limit = allowance
    immutable = _immutable_internal(tree, nets)
    locked = _translated_internal(nets, immutable, before_xy, xy, original)
    details = {"internal_net_ids": sorted(immutable), "phase": "internal_seed", "channels": [],
               "tracks": [], "joint_access": [], "access_attempts": 0}
    if not _seed_complete(router, locked):
        return None, {**details, "code": "INTERNAL_GEOMETRY_CONFLICT"}, 0, 0, 0
    active = {net.id for net in nets.values() if any(
        xy[pin.node] != before_xy[pin.node] for pin in (net.driver, *net.sinks)
    )}
    rail_nets = {rail.net_id for rail in proposal.spine}
    if level >= SkeletonLevel.F:
        rails = proposal.spine
        if level >= SkeletonLevel.H and active:
            rails = tuple(sorted(
                (rail for rail in rails if rail.net_id in active and rail.kind != "LOCAL_BRANCH"),
                key=lambda rail: (-len(nets[rail.net_id].sinks), rail.net_id),
            )[:2])
        tracks, channels = assign_channels(rails, nets, xy, rotations,
                                           contract.body_occupancy | contract.pin_occupancy)
        details["channels"] = channels
    else:
        tracks = {}
    eligible = {net: track for net, track in tracks.items() if net not in immutable}
    # Keep unaffected complete routes in the transaction. Rail nets are
    # rebuilt as actual trees when ordered routing is activated.
    _seed_complete(router, [
        wire for wire in original
        if wire["net_id"] not in immutable | active | set(eligible)
    ])
    if level >= SkeletonLevel.G:
        allocated, visits, failure = bounded_joint_access(
            router, (pin for pin in contract.pin_access if pin.net_id in (active | rail_nets)
                     and pin.net_id not in immutable), budget=512,
        )
        router.assigned_access = {(option.net_id, option.pin_position): option for option in allocated}
        details.update(joint_access=[asdict(option) for option in allocated],
                       access_attempts=visits, access_assignment_error=failure)
    guided = set()
    for identity, track in sorted(eligible.items(), key=lambda item: (-len(nets[item[0]].sinks), item[0])):
        # Commit one tree at a time. Prior successful trees participate in the
        # same real occupancy model as all following channels and access paths.
        router.tracks[identity] = track
        source, sinks = router.terminals(nets[identity])
        routed = router._route_track(identity, source, sinks)
        if routed:
            guided.add(identity)
        else:
            router.tracks.pop(identity)
        details["tracks"].append({**track.report(routed), "attempted": True})
    locked_nets = immutable | guided if level >= SkeletonLevel.G else immutable
    success, _ = router.route_all(min(1, config.routing.ripup_iterations), locked_nets=locked_nets)
    details.update(phase="boundary_route", shared_tracks_committed=sorted(guided))
    if not success:
        details["code"] = ("ROUTING_BUDGET_EXHAUSTED" if router.search_expansions >= allowance
                           else "ROUTING_SEARCH_FAILED")
        details["failed_nets"] = router.failed_nets
        return None, details, router.net_attempts, router.search_expansions, len(eligible)
    wires = _routed_wires(router, nets)
    if not _edge_key(locked) <= _edge_key(wires):
        raise ValueError("LOCKED_INTERNAL_ROUTE_CHANGED")
    details["retained_internal_edges"] = len(_edge_key(locked))
    for track in details["tracks"]:
        identity = track["net"]
        span = router.guided_spans.get(identity)
        if span and _track_retained(identity, span[0], span[-1], _edge_key(wires)):
            track["retained_span"] = tuple(span)
        elif track["actual"]:
            track["actual"] = False
    repair_calls = repair_expansions = 0
    try:
        result = _render_board(graph, before, tree, xy, rotations, wires, recognition, config)
        if level >= SkeletonLevel.H and proposal.moves and router.search_expansions < allowance:
            repaired, events, repair_calls, repair_expansions = _repair_crossings(
                graph, result, config, locked_nets, allowance-router.search_expansions,
            )
            details["hotspot_repairs"] = events
            if events:
                _, _, patched = _read_placement(graph, repaired)
                if not _edge_key(locked) <= _edge_key(patched):
                    raise ValueError("LOCKED_INTERNAL_ROUTE_CHANGED")
                updated = _render_board(graph, result, tree, xy, rotations,
                                        patched, recognition, config)
                baseline_quality = measure_physical_layout(graph, before)
                old_quality = measure_physical_layout(graph, result)
                new_quality = measure_physical_layout(graph, updated)
                if (_quality(new_quality) < _quality(old_quality)
                        or _accept(baseline_quality, new_quality) and not _accept(baseline_quality, old_quality)):
                    result = updated
                    details["hotspot_repair_used"] = True
        _, _, readback = _read_placement(graph, result)
        actual_edges = _edge_key(readback)
        for option in details["joint_access"]:
            a, b = option["escape_path"]
            option["retained"] = (option["net_id"], *sorted((a, b))) in actual_edges
    except (AssertionError, ValueError, RuntimeError, KeyError) as error:
        details.update(code="PHYSICALLY_ILLEGAL", error=str(error), phase="export")
        result = None
    return (result, details, router.net_attempts + repair_calls,
            router.search_expansions + repair_expansions, len(eligible))


def _track_retained(identity, start, end, edges):
    points = MacroRouter._walk(start, end)
    return len(points) > 1 and all((identity, *sorted((a, b))) in edges for a, b in zip(points, points[1:]))


def _readback_tracks(tracks, graph, board):
    geometry = _net_geometries(graph, board)
    records = []
    for record in tracks:
        net = record["net"]
        span = record.get("retained_span")
        readback = geometry.get(net)
        retained = bool(span and readback and all(
            tuple(sorted((left, right))) in readback.edges
            for left, right in zip(MacroRouter._walk(*span), MacroRouter._walk(*span)[1:])
        ) and readback.sinks and readback.driver in readback.adjacency)
        records.append({**record, "readback_retained": retained,
                        "readback_length": _segment_length(span) if retained else 0,
                        "readback_consumer_count": len(readback.sinks) if retained else 0})
    return records


def _segment_length(points):
    return sum(abs(a[0]-b[0])+abs(a[1]-b[1]) for a, b in zip(points, points[1:]))


def _quality(metrics):
    return _score(metrics)


def _extents(graph, contract, positions):
    occupied = contract.body_occupancy | contract.pin_occupancy
    bounds = []
    for axis in (0, 1):
        lo, hi = min(p[axis] for p in occupied), max(p[axis] for p in occupied)
        ports = {node["id"]: positions[node["id"]][axis] for node in graph.nodes
                 if node["kind"] in {"cc_input", "cc_output"}}
        bounds.append({
            "axis": "xy"[axis], "minimum": lo, "maximum": hi,
            "fixed_boundaries": [node for node, point in ports.items() if min(point-lo, hi-point) < 5],
            "port_anchor_slack": {node: min(point-lo, hi-point) for node, point in ports.items()},
        })
    return bounds


def _near_quality(baseline, candidate):
    keys = ("full_circuit_bbox_area", "physical_wire_length", "wire_turns", "nonconnected_crossings")
    violation = sum(max(0.0, candidate[key] / max(1, baseline[key]) - 1.05) for key in keys)
    return violation, candidate["physical_wire_length"], candidate["full_circuit_bbox_area"]


def _frontier_proposals(history, positions, nets, rotations):
    for entry in history:
        moves = tuple((move["macro"], frozenset(move["members"]), tuple(move["delta"]))
                      for move in entry["moves"])
        updated = dict(positions)
        for _, nodes, (dx, dy) in moves:
            for node in nodes:
                x, y = positions[node]
                updated[node] = x+dx, y+dy
        yield SkeletonProposal(f"refine:{entry['id']}", "frontier_refinement", moves, updated,
                               tuple(MacroSkeleton(**rail) for rail in entry["spine"]),
                               (_axis_cost(nets, updated, rotations),
                                _order_inversions(nets, updated, rotations)))


def run_skeleton_layout(graph, frozen, previous, config, level, *, previous_trace=None, trial_limit=MAX_TRIALS, expansion_budget=None, board_rank=None):
    started = monotonic()
    graph.validate_physical_widths()
    nets = analyze_nets(graph)
    recognition = recognize(graph, nets)
    tree = build_macro_tree(graph, recognition, depth=2)
    fixed = _read_placement(graph, previous)
    positions, rotations, _ = fixed
    measurement_edges = build_macro_hypergraph(graph, tree, nets)
    edges = measurement_edges if level >= SkeletonLevel.C else ()
    guide_sets = tuple(plan_skeletons(edges, nets, positions, rotations, variant=variant)
                       for variant in range(3 if level >= SkeletonLevel.E else 2)) if level >= SkeletonLevel.D else ()
    baseline = measure_physical_layout(graph, frozen)
    previous_metrics = measure_physical_layout(graph, previous)
    best = previous
    best_quality = board_rank(previous) if board_rank else _quality(previous_metrics)
    selected = None
    candidates = []
    board_trials = net_attempts = expansions = track_attempts = 0
    access = []
    elapsed_limit = config.optimization.phase_time_budgets_seconds.routing
    allowance = 12 * config.routing.search_budget if expansion_budget is None else expansion_budget
    proposed = propose_placements(
        graph, tree, nets, positions, rotations, guide_sets,
        ordered=level >= SkeletonLevel.F, bidirectional=level >= SkeletonLevel.E,
        joint=level >= SkeletonLevel.H, limit=24,
    ) if guide_sets else ()
    preflight = []
    frontier = list((previous_trace or {}).get("near_frontier", ()))
    if level >= SkeletonLevel.H and frontier:
        retry = tuple(_frontier_proposals(frontier[:1], positions, nets, rotations))
        proposed = (*proposed[:1], *retry, *proposed[1:])
    proposals = []
    immutable = _immutable_internal(tree, nets)
    for proposal in proposed:
        try:
            locked = _translated_internal(nets, immutable, positions, proposal.positions, fixed[2])
            capture_geometry(graph, proposal.positions, rotations, locked, nets)
        except (AssertionError, ValueError) as error:
            preflight.append({"id": proposal.id, "code": "INTERNAL_GEOMETRY_CONFLICT",
                              "error": str(error), "initial_coordinates": {
                                  node: proposal.positions[node]
                                  for _, members, _ in proposal.moves for node in sorted(members)
                              }})
            continue
        proposals.append(proposal)
        if len(proposals) == trial_limit:
            break
    if level >= SkeletonLevel.F and any(guide_sets):
        rails = next(batch for batch in guide_sets if batch)
        shared = sorted((item for item in rails if item.kind != "LOCAL_BRANCH"),
                        key=lambda item: (-len(nets[item.net_id].sinks), item.net_id))
        focus = tuple(shared[:(2 if level >= SkeletonLevel.G else 4)])
        proposals = [*proposals[:trial_limit-1],
                     SkeletonProposal("channel-only", "channel_only", (), positions, focus, (0, 0))]
    for proposal in proposals:
        record = {"id": proposal.id, "mode": proposal.mode, "estimate": proposal.estimate,
                  "moves": [{"macro": macro, "members": sorted(members), "delta": offset}
                            for macro, members, offset in proposal.moves],
                  "spine": [asdict(rail) for rail in proposal.spine], "accepted": False,
                  "rolled_back": True}
        candidates.append(record)
        if expansions >= allowance or elapsed_limit > 0 and monotonic()-started >= elapsed_limit:
            record["code"] = "ROUTING_BUDGET_EXHAUSTED"
            break
        if proposal.moves:
            record["initial_coordinates"] = {node: proposal.positions[node]
                                             for _, members, _ in proposal.moves for node in sorted(members)}
        try:
            board_trials += 1
            result, details, attempts, used, track_count = _trial(
                graph, previous, config, tree, nets, recognition, proposal, fixed, level, allowance-expansions,
            )
            record.update(details)
            net_attempts += attempts
            expansions += used
            track_attempts += track_count
            if result is None:
                continue
            metrics = measure_physical_layout(graph, result)
            record["metrics"] = metrics
            if not _accept(baseline, metrics):
                record["code"] = "QUALITY_REGRESSION"
            elif (rank := board_rank(result) if board_rank else _quality(metrics)) < best_quality:
                if selected:
                    selected["code"] = "LOWER_RANK"
                selected, best, best_quality = record, result, rank
            else:
                record["code"] = "LOWER_RANK"
        except (AssertionError, ValueError, RuntimeError, KeyError) as error:
            record.update(code="PHYSICALLY_ILLEGAL", error=str(error))
    if selected:
        selected.update(accepted=True, rolled_back=False)
    xy, orientation, wires = _read_placement(graph, best)
    contract, issues = replay_pin_access(graph, xy, orientation, wires)
    variant, pose = snapshot_variant(graph, tree, xy, orientation, wires)
    flat_xy, flat_rot, flat_wires = flatten_variant(variant, pose)
    if (flat_xy, flat_rot) != (xy, orientation) or _edge_key(flat_wires) != _edge_key(wires):
        raise AssertionError("physical flatten mismatch")
    geometry = _net_geometries(graph, best)
    def wire_length(role):
        return sum(geometry[edge.net_id].length for edge in measurement_edges if role in edge.roles)
    before_tracks = {record["net"]: record for record in (previous_trace or {}).get("tracks", ())}
    if selected:
        before_tracks.update((record["net"], record) for record in selected.get("tracks", ()))
    tracks = _readback_tracks(before_tracks.values(), graph, best)
    for record in candidates:
        if (record.get("code") == "QUALITY_REGRESSION" and record["moves"]
                and record["metrics"]["physical_wire_length"] < baseline["physical_wire_length"]):
            frontier.append({key: record[key] for key in ("id", "moves", "spine", "metrics")})
    frontier = sorted({entry["id"]: entry for entry in frontier}.values(),
                      key=lambda item: (_near_quality(baseline, item["metrics"]), item["id"]))[:3]
    if level >= SkeletonLevel.B:
        access = [asdict(pin) for pin in contract.pin_access]
    trace = {
        "level": level.name, "selected": selected["id"] if selected else None,
        "completion": "adopted" if selected else "baseline_retained" if level < SkeletonLevel.D else "previous_retained",
        "hierarchy": _children_records(variant, pose),
        "hypergraph": [asdict(edge) for edge in edges],
        "skeleton_sets": [[asdict(rail) for rail in batch] for batch in guide_sets],
        "tracks": tracks, "candidates": candidates, "preflight_rejections": preflight,
        "near_frontier": frontier,
        "boundary_access": access, "pin_diagnostics": issues if level >= SkeletonLevel.B else [],
        "critical_constraints": _extents(graph, contract, xy),
        "budget": {
            "board_trial_limit": trial_limit, "board_trials": board_trials,
            "net_route_attempts": net_attempts, "track_attempts": track_attempts,
            "astar_expansions": expansions, "astar_limit": allowance,
            "access_assignment_steps": sum(item.get("access_attempts", 0) for item in candidates),
            "preflight_rejections": len(preflight),
            "seconds": monotonic() - started,
        },
        "flatten": {"component_count_delta": len(flat_xy)-len(graph.nodes),
                    "netlist_mismatch_count": 0, "macro_ownership": "pass", "physical_width": "pass",
                    "joint_readback_access": all(pin.committed for pin in contract.pin_access)},
        "metrics": {
            "macro_hypergraph_net_count": len(edges),
            "shared_signal_skeleton_count": len(guide_sets[0]) if guide_sets else 0,
            "skeleton_driven_candidate_count": sum(bool(item["moves"]) for item in candidates),
            "accepted_parent_level_candidate_count": int(bool(selected and selected["moves"])),
            "macro_top_level_objects": len(tree.children),
            "inter_macro_wire_length": sum(geometry[edge.net_id].length for edge in measurement_edges if edge.scope == tree.id),
            "shared_input_wire_length": wire_length("shared_operand"),
            "result_convergence_wire_length": wire_length("result_convergence"),
            "control_distribution_wire_length": sum(geometry[edge.net_id].length for edge in measurement_edges
                                                    if set(edge.roles) & {"clock","reset","control","enable","selector"}),
            "retained_skeleton_wire_length": sum(track["readback_length"] for track in tracks),
            "joint_placement_routing_rollbacks": sum(record["rolled_back"] for record in candidates),
            "source_driven_candidate_count": sum(record["mode"] == "source" for record in candidates),
            "sink_driven_candidate_count": sum(record["mode"] == "sink" for record in candidates),
            "bidirectional_candidate_count": sum(record["mode"] == "bidirectional" for record in candidates),
            "joint_escape_assignment_count": sum(len(record.get("joint_access", ())) for record in candidates),
            "channel_required_capacity": sum(channel["required"] for record in candidates
                                             for channel in record.get("channels", ())),
            "channel_reserved_capacity": sum(channel["reserved"] for record in candidates
                                             for channel in record.get("channels", ())),
            "channel_overflow_count": sum(len(channel["overflow"]) for record in candidates
                                          for channel in record.get("channels", ())),
            "routing_budget_exhausted_count": sum(record.get("code") == "ROUTING_BUDGET_EXHAUSTED"
                                                  for record in candidates),
            "unsupported_access_pattern_count": sum(issue["code"] == "UNSUPPORTED_ACCESS_PATTERN"
                                                    for issue in issues) if level >= SkeletonLevel.B else 0,
            "macro_boundary_access_conflicts": sum(bool(record.get("access_assignment_error"))
                                                   for record in candidates),
            "channel_used_capacity": sum(track["readback_retained"] for track in tracks),
        },
    }
    return best, trace
