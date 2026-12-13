"""Bounded feedback transactions over Stage 3/4 physical layouts."""

from dataclasses import asdict, replace
from enum import IntEnum
from hashlib import sha256
import json
from time import monotonic

from .tc_congestion import analyze_congestion, congestion_delta, congestion_summary
from .tc_geometry import cleanup_wires
from .tc_channel_feedback import apply_feedback, local_channels, measure_demand, requests_in_channel
from .tc_layout_quality import _net_geometries, measure_physical_layout
from .tc_macro_experiment import _accept, _edge_key, _read_placement, _routed_wires, _score, _seed_complete
from .tc_macro_skeleton import assign_channels, build_macro_hypergraph, plan_skeletons
from .tc_physical_geometry import capture_geometry
from .tc_physical_macro import build_macro_tree
from .tc_pin_access import bounded_joint_access, replay_pin_access
from .tc_routing_skeleton import SchematicTrack
from .tc_skeleton_experiment import AccessRouter, _immutable_internal, _render_board, _repair_crossings, _translated_internal
from .tc_skeleton_lifecycle import lifecycle, lifecycle_metrics, verify_skeleton
from .tc_structure import recognize
from .tc_topology import analyze_nets


class FeedbackLevel(IntEnum):
    A, B, C, D, E, F, G, H = range(8)


def _geometry_extents(graph, positions, rotations, contract):
    from .tc_geometry import footprint
    cells = contract.body_occupancy | contract.pin_occupancy
    tracks = {}
    for point, axis, identities in contract.track_capacity:
        tracks.setdefault(point, set()).update(identities)
    points = cells | tracks.keys()
    result = []
    for axis in (0, 1):
        low, high = min(p[axis] for p in points), max(p[axis] for p in points)
        edges = []
        for bound in (low, high):
            objects = []
            for node, position in positions.items():
                shape = footprint(graph.nodes[node]["kind"], position, rotations.get(node, 0))
                if any(p[axis] == bound for p in (*shape.body, *shape.inputs, *shape.outputs)):
                    objects.append({"node": node, "kind": graph.nodes[node]["kind"], "anchor": position})
            edges.append({"coordinate": bound, "components": objects, "net_ids": sorted({
                net for point, ids in tracks.items() if point[axis] == bound for net in ids
            })})
        result.append({"axis": "xy"[axis], "span": high-low+1, "bounds": edges})
    return result


def route_transaction(graph, baseline, tree, recognition, nets, config, fixed, updated, tracks,
                      *, allowance, refine=False):
    """Return a new verified board or leave every input snapshot untouched."""
    xy, rotations, original = fixed
    contract = capture_geometry(graph, updated, rotations, [], nets)
    router = AccessRouter(graph, updated, config=config, nets=nets, rotations=rotations, pad=6)
    router.expansion_limit = allowance
    immutable = _immutable_internal(tree, nets) if tree else frozenset()
    locked = _translated_internal(nets, immutable, xy, updated, original)
    record = {"routes_attempted": 0, "astar_expansions": 0, "tracks": [], "affected_nets": [],
              "preserved_nets": [], "locked_internal_nets": sorted(immutable)}
    if not _seed_complete(router, locked):
        return None, record | {"code": "FIXED_GEOMETRY_BLOCKED"}
    moved = {node for node in xy if xy[node] != updated[node]}
    affected = {net.id for net in nets.values()
                if any(pin.node in moved for pin in (net.driver, *net.sinks))}
    by_net = {}
    for wire in original:
        by_net.setdefault(wire["net_id"], []).append(wire)
    for net in sorted(set(nets) - immutable - affected - tracks.keys()):
        if _seed_complete(router, by_net[net]):
            record["preserved_nets"].append(net)
        else:
            affected.add(net)
    affected.update(set(tracks) - immutable)
    affected -= immutable
    record["affected_nets"] = sorted(affected)
    options, visited, reason = bounded_joint_access(
        router, (pin for pin in contract.pin_access if pin.net_id in affected), budget=256,
    )
    router.assigned_access = {(item.net_id, item.pin_position): item for item in options}
    record.update(access_assignment_steps=visited, access_error=reason,
                  access_options=[asdict(option) for option in options])
    for identity in sorted(affected, key=lambda net: (net not in tracks, -len(nets[net].sinks), net)):
        if router.search_expansions >= allowance:
            return None, record | {"code": "ROUTING_BUDGET_EXHAUSTED",
                                   "astar_expansions": router.search_expansions}
        source, sinks = router.terminals(nets[identity])
        track = tracks.get(identity)
        track_ok = False
        if track is not None:
            starts = track.point(track.start), track.point(track.end)
            commit_possible = router._can_commit(identity, list(starts))
            router.tracks[identity] = track
            blocked = []
            if commit_possible:
                record["routes_attempted"] += 1
                track_ok = router._route_track(identity, source, sinks)
            else:
                axis = int(track.vertical)
                for point in router._walk(*starts):
                    via = point in starts
                    if not router._can_use_cell(*point, axis, identity, is_via=via):
                        owners = {grid[point] for grid in (router.pin_net, router.h_occ, router.v_occ, router.via_occ)
                                  if point in grid and grid[point] != identity}
                        blocked.append({"point": point, "body": point in router.body, "net_ids": sorted(owners)})
            router.tracks.pop(identity, None)
            span = router.guided_spans.get(identity)
            record["tracks"].append({
                **track.report(track_ok), "retained_span": span,
                "access_count": sum(item.net_id == identity for item in options),
                "blockers": blocked,
                "reason": ("ROUTE_COMMITTED" if track_ok else "BRANCH_ACCESS_UNRESOLVED" if commit_possible
                           else "SKELETON_GEOMETRY_CONFLICT"),
            })
        if not track_ok:
            record["routes_attempted"] += 1
            if not router._route_net(identity, source, sinks):
                return None, record | {"code": "ROUTING_BUDGET_EXHAUSTED" if router.search_expansions >= allowance
                                       else "ROUTING_SEARCH_FAILED", "failed_net": identity,
                                       "astar_expansions": router.search_expansions}
    result_wires = _routed_wires(router, nets)
    # Remove redundant leaves only on touched nets. Fixed route edges remain exact.
    clean = [wire for wire in result_wires if wire["net_id"] not in affected]
    for identity in sorted(affected):
        wires_for_net = [wire for wire in result_wires if wire["net_id"] == identity]
        clean.extend({**wire, "net_id": identity}
                     for wire in cleanup_wires(wires_for_net, set(router.pin_net)))
    result_wires = clean
    record["astar_expansions"] = router.search_expansions
    if not _edge_key(locked) <= _edge_key(result_wires):
        return None, record | {"code": "LOCKED_INTERNAL_ROUTE_CHANGED"}
    before = _edge_key(wire for wire in original if wire["net_id"] in record["preserved_nets"])
    if not before <= _edge_key(result_wires):
        return None, record | {"code": "PRESERVED_ROUTE_CHANGED"}
    try:
        board = _render_board(graph, baseline, tree, updated, rotations, result_wires, recognition, config)
    except (AssertionError, ValueError) as error:
        return None, record | {"code": "PHYSICAL_VALIDATION_FAILED", "error": str(error)}
    if refine and router.search_expansions < allowance:
        refined, events, calls, count = _repair_crossings(
            graph, board, config, immutable | set(record["preserved_nets"]) |
            {item["net"] for item in record["tracks"] if item["actual"]},
            allowance-router.search_expansions,
        )
        record["routes_attempted"] += calls
        record["astar_expansions"] += count
        record["hotspot_repairs"] = events
        if events:
            _, _, refined_wires = _read_placement(graph, refined)
            if (_edge_key(locked) | before) <= _edge_key(refined_wires):
                try:
                    board = _render_board(graph, board, tree, updated, rotations,
                                          refined_wires, recognition, config)
                except (AssertionError, ValueError) as error:
                    record["hotspot_repair_rollback"] = str(error)
    geometry = _net_geometries(graph, board) if record["tracks"] else {}
    for item in record["tracks"]:
        span = item["retained_span"]
        item["verified_physical_skeleton"] = verify_skeleton(geometry[item["net"]], span)
    return board, record


def _corridor_tracks(channel, feedback, required):
    vertical = channel.axis == 0
    result = {}
    for net, lane in feedback.tracks:
        start, end = required[net]
        start, end = max(channel.along[0], start), min(channel.along[1], end)
        if end > start:
            result[net] = SchematicTrack(net, channel.id, vertical, lane, start, end, ())
    return result


def _optimize_existing_postprocessing(graph, board, recognition, config):
    """Run the existing local pass against the physical pin contract."""
    from .tc_layout_observatory import _build_stage
    from .tc_local_geometry import optimize_local_geometry

    legacy = {}
    try:
        _build_stage(graph, recognition, config, board, {})
        legacy["legacy"] = "pass"
    except (AssertionError, ValueError) as error:
        legacy["legacy"] = str(error)
    try:
        before = _build_stage(graph, recognition, config, board, {}, unified_access=True)
        stages, trace = optimize_local_geometry(
            graph, recognition, before, replace(config, placement=replace(config.placement, candidate_limit=1)),
        )
        result = stages["two_dimensional_compaction"].board
    except (AssertionError, ValueError, RuntimeError) as error:
        return None, {**legacy, "unified": "failed", "reason": str(error)}
    return result, {**legacy, "unified": "pass", "attempts": trace,
                    "candidate_count": sum(map(len, trace.values())),
                    "per_candidate_astar_limit": config.routing.search_budget,
                    "routing_calls_on_completed_trials": sum(item.get("routing_calls", 0)
                                                              for items in trace.values() for item in items),
                    "astar_on_completed_trials": sum(item.get("astar_expansions", 0)
                                                     for items in trace.values() for item in items)}


def _may_postprocess(graph, previous, result, tree, nets):
    old_xy, _, old_wires = _read_placement(graph, previous)
    xy, _, wires = _read_placement(graph, result)
    # The legacy optimizer may move leaves. Only promote rigid moves of the
    # accepted Stage 3/4 child units into this experiment.
    for child in tree.children:
        moves = {(xy[node][0]-old_xy[node][0], xy[node][1]-old_xy[node][1]) for node in child.leaves}
        if len(moves) > 1:
            return False
    immutable = _immutable_internal(tree, nets)
    expected = _translated_internal(nets, immutable, old_xy, xy, old_wires)
    return _edge_key(expected) <= _edge_key(wires)


def run_feedback(graph, baseline, carried, config, level, *, prior=None, stage4_trace=None,
                 limit=3, expansion_budget=None, retain_candidates=False, board_rank=None):
    started = monotonic()
    graph.validate_physical_widths()
    nets = analyze_nets(graph)
    recognition = recognize(graph, nets)
    tree = build_macro_tree(graph, recognition, depth=2)
    fixed = _read_placement(graph, carried)
    xy, rotations, wires = fixed
    contract, diagnostics = replay_pin_access(graph, xy, rotations, wires)
    hypergraph = build_macro_hypergraph(graph, tree, nets)
    rails = plan_skeletons(hypergraph, nets, xy, rotations)
    if stage4_trace and level == FeedbackLevel.B:
        winner = next((entry for entry in stage4_trace.get("candidates", ()) if entry.get("accepted")), {})
        moved = {node for move in winner.get("moves", ()) for node in move["members"]}
        claimed = {item["net_id"] for item in winner.get("spine", ())
                   if any(pin.node in moved for pin in nets[item["net_id"]].sinks)}
        records = lifecycle(graph, carried, winner.get("spine") or rails,
                            placement_used=claimed, attempts=winner.get("tracks", ()))
    elif level == FeedbackLevel.A:
        records = []
    else:
        records = (prior or {}).get("skeleton_lifecycle", lifecycle(graph, carried, rails))
    measured = measure_physical_layout(graph, baseline)
    current = measure_physical_layout(graph, carried)
    kept = carried
    selected = None
    attempts, validated = [], []
    proposals = []
    channels = local_channels(graph, tree, xy, rotations)
    demand = []
    required_by_channel = {}
    for channel in channels:
        required = requests_in_channel(channel, rails, nets, xy, rotations)
        evidence = measure_demand(channel, nets, contract, wires, required)
        demand.append(evidence)
        required_by_channel[channel.id] = required
    channels_by_id = {channel.id: channel for channel in channels}
    demand_records = []
    for item in demand:
        channel = channels_by_id[item.channel_id]
        demand_records.append({
            **asdict(item), "axis": channel.axis, "low": channel.low,
            "high": channel.high, "along": channel.along,
        })
    congestion_before = analyze_congestion(graph, carried, demand=demand_records)

    if level == FeedbackLevel.C and stage4_trace:
        winner = next((entry for entry in stage4_trace["candidates"] if entry.get("accepted")), {})
        replay = {}
        for item in winner.get("tracks", ()):
            if item.get("actual") or len(nets[item["net"]].sinks) < 2:
                continue
            vertical = item["direction"] == "vertical"
            axis = int(vertical)
            a, b = item["start"], item["end"]
            replay[item["net"]] = SchematicTrack(item["net"], item["kind"], vertical,
                                                 a[1-axis], a[axis], b[axis], ())
        if replay:
            proposals.append(("physical:stage4_track_replay", xy, replay, None, ()))
    if level in {FeedbackLevel.C, FeedbackLevel.G}:
        tracks, _ = assign_channels(rails, nets, xy, rotations, contract.body_occupancy | contract.pin_occupancy)
        ranked = sorted(tracks, key=lambda identity: (-len(nets[identity].sinks), identity))
        for net in ranked[:2]:
            if len(nets[net].sinks) >= 2:
                proposals.append((f"physical:{net}", xy, {net: tracks[net]}, None, ()))
    if level in {FeedbackLevel.D, FeedbackLevel.E, FeedbackLevel.G}:
        by_channel = {item.channel_id:item for item in demand}
        for channel in channels:
            info = by_channel[channel.id]
            delta = info.expansion if level == FeedbackLevel.D else -info.contraction if level == FeedbackLevel.E else (
                info.expansion or -info.contraction
            )
            if not delta:
                continue
            for amount in (delta, -1) if delta < -1 else (delta,):
                updated, actual, spacing = apply_feedback(config, channels, channel, info, xy, delta=amount)
                required = required_by_channel[channel.id]
                adjusted = replace(channel, high=channel.high+actual)
                try:
                    moved_contract = capture_geometry(graph, updated, rotations, [], nets)
                    after = measure_demand(adjusted, nets, moved_contract, (), required)
                except (ValueError, AssertionError) as error:
                    attempts.append({"id": channel.id, "code": "FIXED_GEOMETRY_BLOCKED",
                                     "error": str(error), "rolled_back": True})
                    continue
                tracks = _corridor_tracks(adjusted, after, required)
                proposals.append((f"{'expand' if actual > 0 else 'contract'}:{channel.id}:{actual}", updated,
                                  tracks, (channel, adjusted, after), spacing))
    budget = config.routing.search_budget * 8 if expansion_budget is None else expansion_budget
    expanded = used = trials = duplicates = 0
    history = list((prior or {}).get("attempt_signatures", ()))
    seen = set(history)
    original_edges = sorted(_edge_key(wires))

    def rank_for(board, metrics, congestion):
        if board_rank:
            return board_rank(board, congestion)
        return (_score(metrics), congestion["max_pressure"], congestion["hot_bucket_count"])

    best_congestion = congestion_before
    best_rank = rank_for(carried, current, best_congestion)
    if level == FeedbackLevel.G:
        proposals.sort(key=lambda item: not bool(item[3]))
    for identity, updated, tracks, spacing_geometry, spacing in proposals:
        if trials >= limit:
            break
        geometry = (level == FeedbackLevel.G, sorted(updated.items()), sorted((net, track.vertical, track.coordinate, track.start, track.end)
                                                    for net, track in tracks.items()), original_edges)
        key = sha256(json.dumps(geometry).encode()).hexdigest()
        if key in seen:
            duplicates += 1
            continue
        moved = {node: updated[node] for node in xy if xy[node] != updated[node]}
        record = {"id": identity, "moves": moved, "spacing": spacing, "accepted": False,
                  "rolled_back": True, "tracks": []}
        if spacing_geometry:
            a, b, after = spacing_geometry
            record.update(before_gap=a.width, after_gap=b.width, updated_demand=asdict(after),
                          related_neighbor_channels=[channel.id for channel in channels
                                                     if channel.id != a.id and
                                                     (channel.fixed | channel.movable) & a.movable])
        attempts.append(record)
        if expanded >= budget:
            record["code"] = "ROUTING_BUDGET_EXHAUSTED"
            break
        seen.add(key)
        history.append(key)
        trials += 1
        try:
            board, detail = route_transaction(graph, carried, tree, recognition, nets, config, fixed,
                                              updated, tracks, allowance=budget-expanded,
                                              refine=level == FeedbackLevel.G)
            record.update(detail)
            expanded += detail["astar_expansions"]
            used += detail["routes_attempted"]
            if board is None:
                continue
            metrics = measure_physical_layout(graph, board)
            candidate_congestion = analyze_congestion(graph, board, demand=demand_records)
            record["metrics"] = metrics
            record["congestion"] = congestion_summary(candidate_congestion)
            rank = rank_for(board, metrics, candidate_congestion)
            if retain_candidates:
                record["validated_artifact"] = f"candidates/{len(validated)+1:02d}/circuit.data"
                validated.append(board)
            if _accept(measured, metrics) and rank < best_rank:
                kept, selected = board, record
                best_congestion, best_rank = candidate_congestion, rank
            else:
                record["code"] = "QUALITY_REGRESSION" if not _accept(measured, metrics) else "LOWER_RANK"
        except (ValueError, AssertionError, RuntimeError, KeyError) as error:
            record.update(code="PHYSICAL_VALIDATION_FAILED", error=str(error))
    post = {}
    if level == FeedbackLevel.F:
        post_board, post = _optimize_existing_postprocessing(graph, carried, recognition, config)
        if post_board:
            metrics = measure_physical_layout(graph, post_board)
            candidate_congestion = analyze_congestion(graph, post_board, demand=demand_records)
            post["congestion"] = congestion_summary(candidate_congestion)
            rank = rank_for(post_board, metrics, candidate_congestion)
            if _accept(measured, metrics) and rank < best_rank and _may_postprocess(
                graph, carried, post_board, tree, nets,
            ):
                kept, selected = post_board, {"id":"unified-postprocess","moved":{}, "tracks":[]}
                best_congestion = candidate_congestion
            else:
                post["selection"] = "retained_carried_board"
    if selected:
        selected.update(accepted=True, rolled_back=False)
        px, pr, _ = _read_placement(graph, kept)
        updated_rails = plan_skeletons(hypergraph, nets, px, pr)
        by_net = {item["net_id"]: item["track"] for item in records if item.get("track")}
        by_net.update((record["net"], record) for record in selected.get("tracks", ()))
        plans = {item.net_id:item for item in updated_rails}
        for entry in records:
            plans.setdefault(entry["net_id"], entry["planning_geometry"])
        records = lifecycle(graph, kept, tuple(plans.values()),
                            placement_used={item["net_id"] for item in records
                                            if "PLACEMENT_USED" in item["history"]},
                            attempts=tuple(by_net.values()), previous=records)
    px, pr, pw = _read_placement(graph, kept)
    final_contract, final_diagnostics = replay_pin_access(graph, px, pr, pw)
    congestion_after = analyze_congestion(graph, kept, demand=demand_records)
    return kept, {
        "level": level.name, "selected": selected["id"] if selected else None,
        "completion": ("adopted" if selected else "final_retained_previous" if level == FeedbackLevel.H
                       else "untouched" if not proposals and not post else "previous_retained"),
        "best_candidate_id": selected["id"] if selected else (prior or {}).get("best_candidate_id"),
        "attempt_signatures": history[-32:],
        "skeleton_lifecycle": records, "skeleton_metrics": lifecycle_metrics(records),
        "transactions": attempts, "_validated_candidates": validated, "demand": demand_records,
        "channels": [asdict(item) | {"fixed": sorted(item.fixed), "movable": sorted(item.movable)}
                     for item in channels],
        "joint_readback_access": all(pin.committed for pin in final_contract.pin_access),
        "diagnostics": final_diagnostics, "baseline_access_diagnostics": diagnostics,
        "postprocessing": post, "critical_geometry": _geometry_extents(graph, px, pr, final_contract),
        "congestion": {
            "before": congestion_summary(congestion_before),
            "after": congestion_summary(congestion_after),
            "delta": congestion_delta(congestion_before, congestion_after),
            "selected": congestion_summary(best_congestion),
        },
        "budget": {"candidate_limit": limit, "board_trials": trials, "routing_calls": used,
                   "astar_expansions": expanded, "astar_limit": budget, "geometry_duplicates": duplicates,
                   "seconds": monotonic()-started},
        "metrics": measure_physical_layout(graph, kept),
    }
