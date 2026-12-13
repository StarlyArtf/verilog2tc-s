"""Coordinate topology, affinity and regional placement as local transactions."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from time import perf_counter
from types import SimpleNamespace

from .tc_affinity import AffinityLevel, build_affinity_plan, organize_affinity_groups
from .tc_affinity_placement import propose_affinity_geometry
from .tc_geometry import cleanup_wires, footprint
from .tc_layout_invariants import check_invariants, mandatory_failures
from .tc_pattern_layout import generate_local_pattern_candidates
from .tc_region_physical import _trial_moves
from .tc_search_budget import checkpoint
from .tc_topology import analyze_nets
from .tc_topology_patterns import extract_topology_patterns


@dataclass(frozen=True)
class LocalUpdate:
    """One proposed local geometry transaction over a complete placement."""

    name: str
    source: str
    scope: str
    updates: tuple[tuple[int, tuple[int, int], int], ...]
    reason: str
    contributions: tuple[str, ...] = ()


def _rotations(candidate) -> dict[int, int]:
    return {
        index: component.get("rot", 0)
        for index, component in enumerate(candidate.circuit["components"])
    }


def _changes(positions, rotations, candidate_positions, candidate_rotations):
    return tuple(
        (node, tuple(candidate_positions[node]),
         int(candidate_rotations.get(node, rotations.get(node, 0))))
        for node in sorted(positions)
        if (tuple(candidate_positions[node]) != tuple(positions[node])
            or int(candidate_rotations.get(node, rotations.get(node, 0)))
            != rotations.get(node, 0))
    )


def _pattern_updates(graph, recognition, base, config):
    """Let topology-pattern readers propose changes without replacing the board."""
    from .tc_network_topology import analyze_network_topology

    options = config.topology
    if config.signal_organization != "adaptive":
        from dataclasses import replace
        options = replace(options, skeleton_strategy=config.signal_organization)
    nets = analyze_nets(graph)
    topology = analyze_network_topology(graph, nets, recognition, options=options)
    patterns = extract_topology_patterns(graph, recognition, topology)
    rotations = _rotations(base)
    result = []
    for candidate in generate_local_pattern_candidates(graph, patterns, base.positions):
        updates = _changes(
            base.positions, rotations, candidate.positions,
            {node: rotations.get(node, 0) for node in candidate.positions},
        )
        if updates:
            result.append(LocalUpdate(
                f"pattern:{candidate.name}", "pattern", candidate.pattern_id,
                updates, candidate.strategy,
            ))
    return result


def _translation_updates(graph, recognition, base, config):
    """Reuse the regional unit mover as one proposer in the local portfolio."""
    rotations = _rotations(base)
    trial = SimpleNamespace(
        positions=base.positions,
        rotations=rotations,
        trace=base.trace,
        circuit=base.circuit,
        name=base.name,
    )
    result = []
    for move in _trial_moves(graph, recognition, trial, config):
        _, key, dx, dy, nodes, _ = move
        updates = tuple(
            (node, (base.positions[node][0] + dx, base.positions[node][1] + dy),
             rotations.get(node, 0))
            for node in sorted(nodes)
        )
        result.append(LocalUpdate(
            f"translate:{key}", "translation", key, updates,
            f"shift ({dx}, {dy}) toward external pins",
        ))
    return result


def _affinity_updates(graph, recognition, base, config):
    """Expose affinity groups as region-scoped rotations/translations."""
    rigid = set()
    todo = [recognition.root]
    while todo:
        item = todo.pop()
        if item.kind in {"carry_chain", "repeat", "register_bank"}:
            rigid.update(item.nodes)
        todo.extend(item.children)
    plan = build_affinity_plan(graph, recognition, AffinityLevel.E, rigid)
    nets = analyze_nets(graph)
    from .tc_network_topology import analyze_network_topology

    topology = analyze_network_topology(graph, nets, recognition, options=config.topology)
    patterns = extract_topology_patterns(graph, recognition, topology)
    affinity = organize_affinity_groups(plan, patterns)
    rotations = _rotations(base)
    geometry = propose_affinity_geometry(
        graph, affinity, base.positions, rotations,
        recognition=recognition,
        allow_rotations=config.placement.allow_rotations,
    )
    grouped = defaultdict(list)
    for change in geometry.changes:
        grouped[change["group"]].append(change)
    result = []
    for group, changes in sorted(grouped.items()):
        updates = tuple(
            (change["component"], tuple(change["to"]), int(change["rotation"]))
            for change in changes
            if (tuple(change["to"]) != tuple(base.positions[change["component"]])
                or int(change["rotation"]) != rotations.get(change["component"], 0))
        )
        if updates:
            result.append(LocalUpdate(
                f"affinity:{group}", "affinity", group, updates,
                "shared pin access and consumer proximity",
            ))
    return result


def _rigid_nodes(recognition):
    rigid = set()
    todo = [recognition.root]
    while todo:
        item = todo.pop()
        if item.kind in {"carry_chain", "repeat", "register_bank"}:
            rigid.update(item.nodes)
        todo.extend(item.children)
    return rigid


def _problem_nodes(graph, seed, nets, rigid):
    """Expand a local problem by one electrical neighborhood, never the whole net."""
    nodes = set(seed)
    for net in nets.values():
        endpoints = {net.id, *(pin.node for pin in net.sinks)}
        if endpoints & nodes:
            nodes.update(endpoints)
        if len(nodes) >= 48:
            break
    excluded = {
        node["id"] for node in graph.nodes
        if node["kind"] in {"cc_input", "cc_output"}
    }
    return nodes - excluded - rigid


def _joint_legal(graph, recognition, positions, rotations):
    """Reject incompatible algorithm combinations before spending route budget."""
    from .tc_route import build_tc_comps
    from .tc_geometry import check_geometry
    from .tc_layout_invariants import check_port_boundaries

    try:
        components = build_tc_comps(
            graph, positions, rotations=rotations,
        )
        geometry = check_geometry(components, [])
        check_port_boundaries(components, geometry.footprints)
    except (AssertionError, ValueError):
        return False
    return not mandatory_failures(
        check_invariants(graph, recognition, positions)
    )


def _joint_score(graph, nets, backbone_positions, positions, rotations, moved):
    """Cheap joint objective used to select combinations before detailed routing."""
    length = 0
    affected = 0
    for net in nets.values():
        if net.id not in moved and not any(pin.node in moved for pin in net.sinks):
            continue
        affected += 1
        source = footprint(
            graph.nodes[net.id]["kind"], positions[net.id],
            rotations.get(net.id, 0),
        ).output
        if source is None:
            continue
        for pin in net.sinks:
            sink = footprint(
                graph.nodes[pin.node]["kind"], positions[pin.node],
                rotations.get(pin.node, 0),
            ).inputs[pin.index]
            length += abs(source[0] - sink[0]) + abs(source[1] - sink[1])
    area = 0
    points = []
    for node, point in positions.items():
        shape = footprint(
            graph.nodes[node]["kind"], point, rotations.get(node, 0),
        )
        points.extend(shape.body)
        points.extend(shape.inputs)
        points.extend(shape.outputs)
    if points:
        xs, ys = zip(*points)
        area = (max(xs) - min(xs) + 1) * (max(ys) - min(ys) + 1)
    baseline = sum(
        abs(backbone_positions[node][0] - point[0])
        + abs(backbone_positions[node][1] - point[1])
        for node, point in positions.items()
    )
    return length + area // 32 + baseline // 4, affected


def _apply_update(positions, rotations, proposal, *, translation=False):
    nodes = {node for node, _, _ in proposal.updates}
    if translation:
        first, target, _ = proposal.updates[0]
        origin = positions[first]
        dx, dy = target[0] - origin[0], target[1] - origin[1]
        for node, _, rotation in proposal.updates:
            x, y = positions[node]
            positions[node] = x + dx, y + dy
            rotations[node] = rotation
    else:
        for node, point, rotation in proposal.updates:
            positions[node] = point
            rotations[node] = rotation
    return nodes


def _joint_candidates(
    pattern, affinity, translation, graph, recognition,
    backbone_positions, backbone_rotations,
):
    """Enumerate compatible structure/affinity/translation combinations."""
    result = []
    seen = set()
    nets = analyze_nets(graph)
    rigid = _rigid_nodes(recognition)

    def compatible(proposal, problem, moved=()):
        nodes = {node for node, _, _ in proposal.updates}
        return bool(nodes) and nodes <= problem and not nodes & set(moved)

    def consider(scope, label, positions, rotations, contributions):
        updates = _changes(
            backbone_positions, backbone_rotations, positions, rotations,
        )
        if len(contributions) < 2 or not updates or updates in seen:
            return
        moved = {
            node for node, point, rotation in updates
            if point != backbone_positions[node]
            or rotation != backbone_rotations.get(node, 0)
        }
        if not _joint_legal(graph, recognition, positions, rotations):
            return
        score, affected = _joint_score(
            graph, nets, backbone_positions, positions, rotations, moved,
        )
        seen.add(updates)
        result.append((
            score, -affected, len(contributions), scope, label,
            LocalUpdate(
                label, "joint", scope, updates,
                "joint structure, pin access and regional translation",
                tuple(contributions),
            ),
        ))

    for proposal in pattern:
        problem = _problem_nodes(
            graph, {node for node, _, _ in proposal.updates}, nets, rigid,
        )
        start_positions = dict(backbone_positions)
        start_rotations = dict(backbone_rotations)
        pattern_nodes = _apply_update(
            start_positions, start_rotations, proposal,
        )
        affinities = [
            item for item in affinity
            if compatible(item, problem, pattern_nodes)
        ][:3]
        translations = [
            item for item in translation
            if compatible(item, problem)
        ][:3]
        variants = []
        for item in affinities:
            positions, rotations = dict(start_positions), dict(start_rotations)
            _apply_update(positions, rotations, item)
            variants.append((
                positions, rotations, ["pattern", "affinity"],
            ))
        for item in translations:
            positions, rotations = dict(start_positions), dict(start_rotations)
            _apply_update(
                positions, rotations, item, translation=True,
            )
            variants.append((
                positions, rotations, ["pattern", "translation"],
            ))
        for affine in affinities:
            for move in translations:
                positions, rotations = dict(start_positions), dict(start_rotations)
                _apply_update(positions, rotations, affine)
                _apply_update(
                    positions, rotations, move, translation=True,
                )
                variants.append((
                    positions, rotations,
                    ["pattern", "affinity", "translation"],
                ))
        for positions, rotations, contributions in variants:
            consider(
                proposal.scope,
                f"joint:{proposal.scope}:{proposal.name}:"
                + "+".join(contributions[1:]),
                positions, rotations, contributions,
            )
    for proposal in affinity:
        problem = _problem_nodes(
            graph, {node for node, _, _ in proposal.updates}, nets, rigid,
        )
        placements = [item for item in translation if compatible(item, problem)]
        for move in placements[:4]:
            positions, rotations = dict(backbone_positions), dict(backbone_rotations)
            _apply_update(positions, rotations, proposal)
            _apply_update(positions, rotations, move, translation=True)
            consider(
                proposal.scope, f"joint:{proposal.scope}:affinity+translation",
                positions, rotations, ["affinity", "translation"],
            )

    ordered = sorted(result, key=lambda item: item[:-1])
    return [item[-1] for item in ordered]


def _route_cells(points):
    cells = set()
    for start, end in zip(points, points[1:]):
        dx = (end[0] > start[0]) - (end[0] < start[0])
        dy = (end[1] > start[1]) - (end[1] < start[1])
        cells.update(
            (start[0] + step * dx, start[1] + step * dy)
            for step in range(abs(end[0] - start[0]) + abs(end[1] - start[1]) + 1)
        )
    return cells


def _affected_nets(graph, base_positions, base_rotations, positions, rotations, wires):
    nets = analyze_nets(graph)
    moved = {
        node for node in base_positions
        if positions[node] != base_positions[node]
        or rotations.get(node, 0) != base_rotations.get(node, 0)
    }
    affected = {
        net.id for net in nets.values()
        if net.id in moved or any(pin.node in moved for pin in net.sinks)
    }
    moved_cells = set()
    for node in moved:
        kind = graph.nodes[node]["kind"]
        for point, angle in (
            (base_positions[node], base_rotations.get(node, 0)),
            (positions[node], rotations.get(node, 0)),
        ):
            shape = footprint(kind, point, angle)
            moved_cells.update(shape.body, shape.inputs, shape.outputs)
    for wire in wires:
        net = wire["net_id"]
        if net in affected:
            continue
        if moved_cells & _route_cells(wire["points"]):
            affected.add(net)
    return affected


def route_local_update(
    graph, recognition, config, base_positions, base_rotations,
    positions, rotations, base_wires, *, remaining,
):
    """Route only changed and obstructing nets, or return no transaction."""
    from .tc_route import MazeRouter, build_tc_comps
    from .tc_validation import validate_layout

    nets = analyze_nets(graph)
    affected = _affected_nets(
        graph, base_positions, base_rotations, positions, rotations, base_wires,
    )
    router = MazeRouter(
        graph, positions, pad=6, config=config, nets=nets,
        rotations=rotations,
    )
    router.expansion_limit = max(0, remaining[0])
    frozen = set(nets) - affected
    by_net = defaultdict(list)
    for wire in base_wires:
        by_net[wire["net_id"]].append(wire)
    for net in sorted(tuple(frozen)):
        wires = by_net.get(net, ())
        expected = sum(len(wire["points"]) - 1 for wire in wires)
        if len(router.seed_trial_wires(wires)) != expected:
            router._uncommit_net(net)
            frozen.remove(net)
            affected.add(net)
    try:
        ok, _ = router.route_all(
            min({"fast": 1, "normal": 2, "thorough": 3}[config.effort],
                config.routing.ripup_iterations),
            locked_nets=frozen, active_nets=affected,
        )
        record = {
            "affected_nets": sorted(affected),
            "frozen_nets": sorted(frozen),
            "astar_expansions": router.search_expansions,
            "failed_nets": list(router.failed_nets),
        }
        if not ok:
            return None, record | {"code": "LOCAL_ROUTE_FAILED"}
        pin_points = set(router.pin_net)
        result = []
        for net in sorted(nets):
            if net in affected:
                result.extend(
                    {**wire, "net_id": net}
                    for wire in cleanup_wires(
                        router.export_wires((net,)), pin_points,
                    )
                )
            else:
                result.extend(by_net.get(net, ()))
        board = {
            "components": build_tc_comps(
                graph, positions, rotations=rotations,
            ),
            "wires": result,
        }
        validate_layout(graph, board)
        if mandatory_failures(check_invariants(graph, recognition, positions)):
            raise ValueError("local update violates mandatory structure geometry")
        return result, record
    finally:
        remaining[0] -= router.search_expansions


def apply_local_portfolio(graph, recognition, config, base, evaluate):
    """Hill-climb local proposals while keeping every rejected region untouched."""
    limit = {
        "fast": 0,
        "normal": min(config.placement.candidate_limit,
                      max(4, config.optimization.local_refinement_iterations * 2)),
        "thorough": min(config.placement.candidate_limit,
                        max(8, config.optimization.local_refinement_iterations * 3)),
    }[config.effort]
    trace = {
        "enabled": limit > 0,
        "mode": "joint_local_problem",
        "backbone": base.name,
        "attempt_limit": limit,
        "attempts": [],
        "proposers": [],
        "local_fallbacks": 0,
        "whole_circuit_fallbacks": 0,
        "selected": base.name,
    }
    if limit <= 0 or not config.hierarchy.local_fallback:
        return base, trace

    batches = {}
    for source, factory in (
        ("pattern", _pattern_updates),
        ("translation", _translation_updates),
        ("affinity", _affinity_updates),
    ):
        try:
            batches[source] = factory(graph, recognition, base, config)
        except (AssertionError, KeyError, RuntimeError, ValueError):
            batches[source] = []
    proposals = _joint_candidates(
        batches.get("pattern", ()),
        batches.get("affinity", ()),
        batches.get("translation", ()),
        graph, recognition, base.positions, _rotations(base),
    )[:limit]
    trace["joint_candidate_count"] = len(proposals)
    trace["proposers"] = sorted({
        source for proposal in proposals for source in proposal.contributions
    })

    current = base
    current_wires = list(base.circuit["wires"])
    current_rotations = _rotations(base)
    committed_nodes = set()
    remaining = [max(0, config.routing.search_budget)]
    for proposal in proposals:
        checkpoint()
        proposal_nodes = {node for node, _, _ in proposal.updates}
        if proposal_nodes & committed_nodes:
            continue
        positions = dict(current.positions)
        rotations = dict(current_rotations)
        for node, point, rotation in proposal.updates:
            positions[node] = point
            rotations[node] = rotation
        if all(positions[node] == current.positions[node]
               and rotations.get(node, 0) == current_rotations.get(node, 0)
               for node, _, _ in proposal.updates):
            continue
        record = {
            "name": proposal.name,
            "source": proposal.source,
            "scope": proposal.scope,
            "contributions": list(proposal.contributions),
            "components": sorted(node for node, _, _ in proposal.updates),
            "accepted": False,
            "rolled_back": True,
        }
        trace["attempts"].append(record)
        begin = perf_counter()
        try:
            wires, detail = route_local_update(
                graph, recognition, config, current.positions,
                current_rotations, positions, rotations, current_wires,
                remaining=remaining,
            )
            record.update(detail)
            if wires is None:
                record["reason"] = detail.get("code", "LOCAL_ROUTE_FAILED")
                trace["local_fallbacks"] += 1
                continue
            trial = evaluate(
                f"{current.name}+{proposal.source}", positions, wires,
                dict(current.trace), perf_counter() - begin, rotations=rotations,
            )
            record["score_before"] = current.score
            record["score_after"] = trial.score
            if trial.score < current.score:
                record.update(accepted=True, rolled_back=False)
                trace["selected"] = trial.name
                current, current_wires = trial, wires
                current_rotations = rotations
                committed_nodes.update(proposal_nodes)
            else:
                record["reason"] = "no score improvement"
                trace["local_fallbacks"] += 1
        except (AssertionError, KeyError, RuntimeError, ValueError) as error:
            record["reason"] = str(error)
            trace["local_fallbacks"] += 1
        finally:
            record["remaining_expansions"] = remaining[0]
    trace["remaining_expansions"] = remaining[0]
    if current is not base:
        current.trace["local_portfolio"] = trace
    return current, trace
