"""Physical macro candidate transactions for the Observatory experiment."""

from collections import defaultdict
from dataclasses import asdict, replace
from enum import IntEnum
import hashlib
import json
from time import monotonic
from types import SimpleNamespace

from .tc_binary import parse_circuit_bytes
from .tc_layout_invariants import check_invariants, check_port_boundaries, mandatory_failures
from .tc_layout_quality import _net_geometries, measure_physical_layout
from .tc_layout_quality_report import _circuit_bytes
from .tc_affinity_placement import component_area
from .tc_macro_placement import pin_driven_proposals
from .tc_network_topology import analyze_network_topology
from .tc_pattern_geometry import extract_rigid_geometry_scopes
from .tc_spacing import SpacingPlan
from .tc_physical_geometry import capture_geometry, pin_diagnostics, wire_edges
from .tc_physical_macro import build_macro_tree, flatten_variant, net_partition, snapshot_variant
from .tc_quality_preview import _wire_owners
from .tc_route import MazeRouter, build_tc_comps
from .tc_structure import recognize
from .tc_topology import analyze_nets
from .tc_validation import layout_components, validate_layout


class MacroLevel(IntEnum):
    A = 0
    B = 1
    C = 2
    D = 3
    E = 4
    F = 5


class MacroRouter(MazeRouter):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.net_attempts = 0

    def _route_net(self, net_id, source, targets):
        self.net_attempts += 1
        return super()._route_net(net_id, source, targets)

    def terminals(self, net):
        return (self.footprints[net.driver.node].output,
                [self.footprints[pin.node].inputs[pin.index] for pin in net.sinks])


def _edge_key(wires):
    return {(net, *sorted((a, b))) for net, a, b in wire_edges(wires)}


def _routed_wires(router, ids):
    return [{**wire, "net_id": net} for net in sorted(ids) if router.net_paths.get(net)
            for wire in router.export_wires((net,))]


def _seed_complete(router, wires):
    grouped = defaultdict(list)
    for wire in wires:
        grouped[wire["net_id"]].append(wire)
    accepted = True
    for net, group in sorted(grouped.items()):
        expected = sum(len(wire["points"]) - 1 for wire in group)
        if len(router.seed_trial_wires(group)) != expected:
            router._uncommit_net(net)
            accepted = False
    return accepted


def trial_geometry_key(graph, config, proposal, seed_wires, fixed):
    """Cache identity uses physical connectivity, routes and orientation, not instance names."""
    payload = (
        "tc-v16", graph.nodes, asdict(config.routing), sorted(proposal.internal),
        sorted(proposal.positions.items()), sorted(proposal.rotations.items()),
        sorted(fixed.items()), sorted(_edge_key(seed_wires)),
        sorted(_edge_key(proposal.preserved_routes)),
    )
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).digest()


def _trial_route(graph, config, nets, proposal, original, fixed, *, expansion_limit=None):
    positions, rotations = proposal.positions, proposal.rotations
    moved = {node for node, (point, angle) in fixed.items()
             if positions[node] != point or rotations.get(node, 0) != angle}
    router = MacroRouter(graph, positions, pad=6, config=config, nets=nets, rotations=rotations)
    router.expansion_limit = expansion_limit
    # Generate child-local routes before seeding the unaffected outer routes.
    # Child routes then remain locked during the shared boundary search.
    attempts = 0
    if proposal.preserved_routes and not _seed_complete(router, proposal.preserved_routes):
        return None, 0, {"phase": "internal_route", "seed_conflict": True}
    for net_id in sorted(proposal.internal):
        net = nets[net_id]
        source, targets = router.terminals(net)
        attempts += 1
        if not router._route_net(net_id, source, targets):
            return None, attempts, {"phase": "internal_route", "net_id": net_id, "astar_expansions": router.search_expansions}
    locked_routes = _routed_wires(router, proposal.internal)
    affected = {net.id for net in nets.values() if any(
        pin.node in moved for pin in (net.driver, *net.sinks)
    )}
    candidates = [wire for wire in original if wire["net_id"] not in affected | proposal.internal]
    _seed_complete(router, candidates)
    allowed_ripup = min(1, config.routing.ripup_iterations)
    ok, _ = router.route_all(allowed_ripup, locked_nets=proposal.internal)
    if not ok:
        return None, router.net_attempts, {
            "phase": "boundary_route", "failed_nets": router.failed_nets, "astar_expansions": router.search_expansions,
            "locked_internal_wire_length": len(_edge_key(locked_routes)),
        }
    wires = _routed_wires(router, nets)
    if not _edge_key(locked_routes) <= _edge_key(wires):
        raise ValueError("Joint routing changed a locked child's completed route")
    return wires, router.net_attempts, {
        "phase": "joint_route", "astar_expansions": router.search_expansions, "locked_internal_wire_length": len(_edge_key(locked_routes)),
        "locked_nets": sorted(proposal.internal), "affected_nets": sorted(affected),
    }


def _board(graph, before, positions, rotations, wires, recognition, config):
    if mandatory_failures(check_invariants(graph, recognition, positions)):
        raise ValueError("STRUCTURE_CONSTRAINT_CONFLICT")
    components = build_tc_comps(graph, positions, seed=config.layout.seed, rotations=rotations)
    board = {**before, "components": components, "wires": wires}
    geometry = validate_layout(graph, board)
    check_port_boundaries(components, geometry.footprints, gaps=(2, 2))
    result = parse_circuit_bytes(_circuit_bytes(board), legacy_fallback=False)
    validate_layout(graph, result)
    xy, orientation, labeled = _read_placement(graph, result)
    contract = capture_geometry(graph, xy, orientation, labeled)
    if any(not pin.committed for pin in contract.pin_access):
        raise ValueError("PIN_ACCESS_UNAVAILABLE")
    return result


def _accept(before, after):
    area, length, turns, crossings = (
        "full_circuit_bbox_area", "physical_wire_length", "wire_turns", "nonconnected_crossings",
    )
    return (after[area] <= before[area] * 1.05
            and after[length] <= before[length] * 1.05
            and after[turns] <= max(before[turns] + 2, before[turns] * 1.05)
            and after[crossings] <= before[crossings] * 1.05)


def _score(metrics):
    return tuple(metrics[key] for key in ("physical_wire_length", "nonconnected_crossings",
                                         "wire_turns", "full_circuit_bbox_area"))


def _locked_wire_preserved(internal, before, after):
    return _edge_key(wire for wire in before if wire["net_id"] in internal) == _edge_key(
        wire for wire in after if wire["net_id"] in internal
    )


def _children_records(variant, pose):
    leaf_count = len(variant.macro.leaves)
    record = {
        "id": variant.id, "kind": variant.macro.kind, "leaves": sorted(variant.macro.leaves),
        "leaf_count": leaf_count, "origin": pose.offset, "rotation": pose.rotation,
        "route_state": variant.state, "obligations": variant.obligations,
        "constraints": variant.macro.constraints, "evidence": variant.macro.evidence,
        "ports": [asdict(port) for port in variant.ports],
        "local_routes": variant.routes, "spacing_scopes": variant.spacing,
    }
    record["children"] = [_children_records(child, pose.compose(transform))
                          for child, transform in variant.children]
    return record


def _read_placement(graph, board):
    components = layout_components(graph, board["components"])
    positions = {node: component["pos"] for node, component in enumerate(components)}
    rotations = {node: component["rot"] for node, component in enumerate(components)}
    wires = [{**wire, "net_id": owner} for owner, group in _wire_owners(graph, board) for wire in group]
    return positions, rotations, wires


def _rejection_code(error):
    message = str(error)
    if "PIN_ACCESS_UNAVAILABLE" in message:
        return "PIN_ACCESS_UNAVAILABLE"
    if "STRUCTURE_CONSTRAINT_CONFLICT" in message:
        return "STRUCTURE_CONSTRAINT_CONFLICT"
    if "Pin collision" in message or "Pin conflict" in message:
        return "PIN_ESCAPE_CONFLICT"
    if "footprint" in message:
        return "FOOTPRINT_CONFLICT"
    if "boundary" in message or "access channel" in message:
        return "GROUP_BOUNDARY_CONFLICT"
    return "PHYSICAL_VALIDATION_FAILED"


def run_macro_layout(graph, before, config, level, *, spacing=(), strong_only=False, trial_limit=None, expansion_budget=None, board_rank=None):
    """Run independently of production topology selection and preserve its fallback."""
    started = monotonic()
    graph.validate_physical_widths()
    positions, rotations, wires = _read_placement(graph, before)
    nets = analyze_nets(graph)
    recognition = recognize(graph, nets)
    levels_enabled = level >= MacroLevel.C
    tree = build_macro_tree(graph, recognition, depth=2 if level >= MacroLevel.D else 1,
                            strong_only=strong_only, ungrouped=not levels_enabled)
    metrics_before = measure_physical_layout(graph, before)
    result = before
    selected = None
    contract = capture_geometry(graph, positions, rotations, wires, nets)
    diagnostics = pin_diagnostics(contract, "stage25-e", "circuit") if level >= MacroLevel.B else []
    records = []
    max_trials = 4 if level >= MacroLevel.E else 2
    if trial_limit is not None:
        max_trials = min(max_trials, trial_limit)
    proposals = (pin_driven_proposals(graph, tree, nets, positions, rotations, level,
                                      wires=wires, limit=max_trials)
                 if levels_enabled else ())
    preferred = {net_id for macro in tree.children for group in (macro, *macro.children)
                 if group.kind == "strong" and "lowering_provenance_affinity" in group.evidence
                 for net_id in net_partition(group, nets)[0]}

    def locality(board):
        geometries = _net_geometries(graph, board) if preferred else {}
        return sum(geometries[net].length for net in preferred)

    best_rank = board_rank(before) if board_rank else (locality(before), *_score(metrics_before))
    fixed = {node: (point, rotations.get(node, 0)) for node, point in positions.items()}
    trials = [(proposal, wires, fixed) for proposal in proposals]
    route_calls = net_attempts = cache_hits = expanded = 0
    trial_cache = {}
    deadline = config.optimization.phase_time_budgets_seconds.routing
    compaction_planned = False
    for index in range(len(trials)):
        proposal, seed_wires, seed_positions = trials[index]
        if level >= MacroLevel.F and index == max_trials - 1 and selected is not None:
            current_xy, current_rot, current_wires = _read_placement(graph, result)
            compaction = pin_driven_proposals(
                graph, tree, nets, current_xy, current_rot, level, wires=current_wires, limit=12,
            )
            current_area = component_area(graph, current_xy, current_rot)
            compact = next((
                item for item in compaction if item.preserved_routes
                and component_area(graph, item.positions, item.rotations) <= current_area
            ), None)
            if compact is not None:
                proposal = replace(compact, id=f"{compact.id}:post-compose")
                seed_wires = current_wires
                seed_positions = {node: (point, current_rot[node]) for node, point in current_xy.items()}
                compaction_planned = True
        record = {
            "id": proposal.id, "scope": proposal.scope, "state": "unrouted", "accepted": False,
            "rolled_back": True, "budget_exhausted": False, "baseline_preserved": True,
            "changed": [{
                "node": node, "from": point, "to": proposal.positions[node],
                "rotation": proposal.rotations.get(node, 0),
            } for node, (point, angle) in fixed.items()
                if proposal.positions[node] != point or proposal.rotations.get(node, 0) != angle],
        }
        records.append(record)
        if ((expansion_budget is not None and expanded >= expansion_budget)
                or (deadline > 0 and monotonic() - started >= deadline)):
            record.update(code="ROUTING_BUDGET_EXHAUSTED", budget_exhausted=True, phase="before_route")
            break
        try:
            if mandatory_failures(check_invariants(graph, recognition, proposal.positions)):
                raise ValueError("STRUCTURE_CONSTRAINT_CONFLICT")
            contract = capture_geometry(graph, proposal.positions, proposal.rotations, [], nets)
            changed = {move["node"] for move in record["changed"]}
            record["pin_diagnostics"] = [
                issue for issue in pin_diagnostics(contract, proposal.id, proposal.scope)
                if issue["component"] in changed
            ]
            key = trial_geometry_key(graph, config, proposal, seed_wires, seed_positions)
            cached = trial_cache.get(key)
            if cached is None:
                route_calls += 1
                caps = {} if expansion_budget is None else {"expansion_limit": expansion_budget-expanded}
                trial_wires, attempts, details = _trial_route(
                    graph, config, nets, proposal, seed_wires, seed_positions, **caps,
                )
                expanded += details.get("astar_expansions", 0)
                net_attempts += attempts
                record.update(details)
                if trial_wires is None:
                    record.update(code="ROUTING_SEARCH_FAILED",
                                  state="partially_routed_with_contract"
                                  if "locked_internal_wire_length" in details else "unrouted",
                                  obligations=details.get("failed_nets", (details.get("net_id"),)))
                    continue
                board = _board(graph, before, proposal.positions, proposal.rotations,
                               trial_wires, recognition, config)
                trial_m = measure_physical_layout(graph, board)
                trial_cache[key] = board, trial_m, details
            else:
                board, trial_m, details = cached
                cache_hits += 1
                record.update(details, cache_hit=True)
            record.update(state="fully_routed", metrics=trial_m)
            if not _accept(metrics_before, trial_m):
                record["code"] = "QUALITY_REGRESSION"
                continue
            local_cost = locality(board)
            record["preferred_internal_wire_length"] = local_cost if preferred else None
            rank = board_rank(board) if board_rank else (local_cost, *_score(trial_m))
            if rank < best_rank:
                result, selected = board, record
                best_rank = rank
            else:
                record["code"] = "LOWER_RANK"
        except (AssertionError, ValueError, RuntimeError, KeyError) as error:
            record.update(state="invalid", code=_rejection_code(error), error=str(error),
                          phase=record.get("phase", "geometry"))
    if selected is not None:
        selected.update(accepted=True, rolled_back=False, baseline_preserved=False)
        for record in records:
            if record is not selected and record["state"] == "fully_routed":
                record.setdefault("code", "LOWER_RANK")
    final_xy, final_rot, final_wires = _read_placement(graph, result)
    if levels_enabled and not spacing:
        spacing_plan = SpacingPlan(config.geometry)
        spacing_plan.seed_floorplan(
            graph, SimpleNamespace(slots=final_xy), analyze_network_topology(graph, nets, recognition),
            geometry_scopes=extract_rigid_geometry_scopes(recognition),
        )
        spacing = tuple(asdict(decision) for decision in spacing_plan.snapshot()
                        if decision.scope_id is not None)
    variant, transform = snapshot_variant(graph, tree, final_xy, final_rot, final_wires,
                                          nets=nets, spacing=spacing)
    xy, orientation, flat_wires = flatten_variant(variant, transform)
    if xy != final_xy or orientation != final_rot or _edge_key(flat_wires) != _edge_key(final_wires):
        raise AssertionError("Recursive flatten changed placements or routes")
    if selected:
        metadata = {(wire["net_id"], min(tuple(wire["points"]), tuple(reversed(wire["points"])))): wire
                    for wire in final_wires}
        for wire in flat_wires:
            key = wire["net_id"], min(wire["points"], wire["points"][::-1])
            original = metadata[key]
            wire.update(color=original["color"], comment=original.get("comment", ""))
        output = _board(graph, result, xy, orientation, flat_wires, recognition, config)
    else:
        output = result
    hierarchy = _children_records(variant, transform)
    return output, {
        "level": level.name, "selected": selected["id"] if selected else None,
        "completion": "macro_adopted" if selected else "baseline_retained",
        "hierarchy": hierarchy, "candidates": records,
        "pin_diagnostics": diagnostics,
        "budget": {"board_trials_limit": max_trials, "board_trials": route_calls,
                   "net_route_attempts": net_attempts, "astar_expansions": expanded, "ripup_rounds_per_trial": min(1, config.routing.ripup_iterations),
                   "seconds": monotonic() - started, "post_compose_trial": compaction_planned,
                   "validated_cache_hits": cache_hits},
        "flatten": {"component_count_delta": len(xy) - len(graph.nodes), "netlist_mismatch_count": 0,
                    "drc": "pass", "v16_lvs": "pass", "physical_widths": "pass",
                    "unique_leaf_ownership_violations": 0},
        "top_level_search_object_count": len(variant.children),
        "leaf_component_count": len(xy),
    }
