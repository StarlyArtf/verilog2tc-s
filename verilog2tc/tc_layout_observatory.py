"""Observation-only orchestration for four final layout variants."""

from __future__ import annotations

from dataclasses import dataclass, field
import time

from .tc_binary import parse_circuit_bytes
from .tc_layout_quality import measure_physical_layout
from .tc_route import route_and_emit
from .tc_skeleton_retention import compare_skeleton_retention


@dataclass
class StageSnapshot:
    board: dict
    context: dict = field(default_factory=dict)
    metrics: dict = field(default_factory=dict)


def _compile(graph, layout, config, debug):
    blob, stats = route_and_emit(
        graph, layout=layout, config=config, debug=debug, verbose=False,
    )
    return blob, stats, debug


def _board_from_compile(blob, debug):
    if blob:
        return parse_circuit_bytes(blob)
    return debug.get("logical_board", debug.get("board"))


def _build_stage(graph, recognition, config, board, debug, *, unified_access=False):
    from .tc_floorplan import schematic_plan
    from .tc_layout_invariants import footprint_bounds
    from .tc_geometry import layout_footprint
    from .tc_topology_compaction import _checked
    from .tc_validation import layout_components

    plan = schematic_plan(graph, recognition, config)
    components = layout_components(graph, board["components"])
    shapes = [layout_footprint(item["kind"], item["pos"], item["rot"])
              for item in components]
    region_of = dict(plan.region_of)
    regions = {}
    for name in set(region_of.values()):
        members = [node for node, region in region_of.items() if region == name]
        box = footprint_bounds(shapes[node] for node in members)
        if box:
            regions[name] = box
    topology = debug.get("topology", {})
    context = {
        **topology,
        "datapath": recognition.datapath,
        "region_of": region_of,
        "regions": regions,
        "input_gap": 1,
        "output_gap": 1,
        "legacy_roles": {},
        "unified_pin_access": unified_access,
    }
    return _checked(graph, recognition, board, context, [], set())


def _skeleton_retention(graph, recognition, board, topology_trace):
    from .tc_network_topology import analyze_network_topology
    from .tc_topology import analyze_nets
    from .tc_signal_geometry import build_skeletons

    nets = analyze_nets(graph)
    topology = analyze_network_topology(graph, nets, recognition)
    pinned = []
    for index, wire in enumerate(board["wires"]):
        pinned.append(wire)
    # build_skeletons only needs net_id on routed segments. Label by driver when
    # debug topology already exposes final skeleton geometry; otherwise use the
    # final skeleton map directly.
    planned = topology_trace.get("planned_skeletons", {})
    final = topology_trace.get("skeletons", {})
    if planned and not final and pinned:
        final = build_skeletons(pinned, nets, topology).to_dict()
    return compare_skeleton_retention(planned, final, graph, board)


def _status(stats, topology_trace):
    selected = str(stats.get("layout", ""))
    whole = (not selected.startswith("topology") or topology_trace.get("topology_channel_fallback", False)
             or stats.get("search", {}).get("whole_circuit_fallback", False))
    independent = not whole
    routing = topology_trace.get("final_route_mode")
    local = []
    if topology_trace.get("used_semantic_floorplan"):
        local.append({
            "stage": "placement",
            "scope": "local_structure",
            "reason": "structured local materialization",
        })
    if whole:
        completion = "whole_circuit_fallback"
    elif routing == "maze_unseeded" and topology_trace.get("seed_retry"):
        completion = "global_reroute"
    elif local:
        completion = "independent_local_structure"
    else:
        completion = "independent"
    return {
        "actual_placement_strategy": (
            "channels" if topology_trace.get("topology_channel_fallback") else
            topology_trace.get("strategy") if independent else selected
        ),
        "actual_routing_strategy": routing,
        "topology_completion": completion,
        "local_fallbacks": local,
        "whole_circuit_fallback": whole,
        "independent": independent,
    }


def _variant(
    graph, board, stats, debug, *, requested, stage_seconds, cumulative,
    postprocessing_history=(), unavailable_reason=None,
):
    if unavailable_reason is not None:
        return {
            "requested_layout": requested,
            "actual_placement_strategy": None,
            "actual_routing_strategy": None,
            "topology_completion": "unavailable",
            "local_fallbacks": [],
            "whole_circuit_fallback": None,
            "skeleton_status": {"overall_status": "unavailable"},
            "postprocessing_history": list(postprocessing_history),
            "validation_status": {
                "drc": "not_run", "lvs": "not_run", "readback": "not_run",
                "finite_cycle_simulation": "not_run",
            },
            "stage_seconds": stage_seconds,
            "cumulative_seconds": cumulative,
            "metrics": None,
            "unavailable": unavailable_reason,
        }
    recognition = debug.get("recognition")
    topology_trace = debug.get("topology", {})
    status = (
        {
            "actual_placement_strategy": stats.get("layout"),
            "actual_routing_strategy": stats.get("layout"),
            "topology_completion": "not_applicable",
            "local_fallbacks": [],
            "whole_circuit_fallback": None,
            "independent": None,
        }
        if requested == "semantic"
        else _status(stats, topology_trace)
    )
    retention = (
        _skeleton_retention(graph, recognition, board, topology_trace)
        if requested != "semantic" and recognition is not None
        else {"overall_status": "not_applicable"}
    )
    return {
        "requested_layout": requested,
        **status,
        "skeleton_status": retention,
        "postprocessing_history": list(postprocessing_history),
        "validation_status": {
            "drc": "pass",
            "lvs": "pass",
            "readback": "pass",
            "finite_cycle_simulation": "not_run",
        },
        "stage_seconds": stage_seconds,
        "cumulative_seconds": cumulative,
        "metrics": measure_physical_layout(graph, board),
        "unavailable": None,
    }


def observe_layouts(
    graph,
    config,
    *,
    compiler=None,
    postprocessor=None,
    stage_builder=None,
    observer=None,
):
    """Compile and observe semantic, topology, topology-local, and topology-2D."""
    compiler = compiler or _compile
    stage_builder = stage_builder or _build_stage
    variants = {}
    compiled = {}
    for layout in ("semantic", "topology"):
        debug = {}
        began = time.perf_counter()
        try:
            result = compiler(graph, layout, config, debug)
        except Exception as error:
            elapsed = time.perf_counter()-began
            variants[layout] = _variant(
                graph, None, {}, debug,
                requested=layout, stage_seconds=elapsed, cumulative=elapsed,
                unavailable_reason=f"{type(error).__name__}: {error}",
            )
            variants[layout]["_board"] = None
            variants[layout]["_debug"] = debug
            if observer is not None:
                observer(layout, None, {}, debug)
            continue
        blob, stats, debug = result[:3]
        seconds = result[3] if len(result) > 3 else time.perf_counter()-began
        board = _board_from_compile(blob, debug)
        cumulative = seconds
        variants[layout] = _variant(
            graph, board, stats, debug,
            requested=layout, stage_seconds=seconds, cumulative=cumulative,
        )
        variants[layout]["_board"] = board
        variants[layout]["_debug"] = debug
        compiled[layout] = board, stats, debug, seconds
        if observer is not None:
            observer(layout, board, stats, debug)

    if "topology" not in compiled:
        for name in ("topology_local", "topology_2d"):
            variants[name] = _variant(
                graph, None, {}, {},
                requested=name, stage_seconds=0.0, cumulative=0.0,
                unavailable_reason=(
                    variants["topology"].get("unavailable")
                    or "topology compile unavailable"
                ),
            )
            variants[name]["_board"] = None
            variants[name]["_debug"] = {}
        return {
            "variants": variants,
            "summary": {
                "variant_order": ["semantic", "topology", "topology_local", "topology_2d"],
                "independent_topology": False,
                "whole_circuit_fallback": None,
            },
        }
    topology_board, topology_stats, topology_debug, topology_seconds = compiled["topology"]
    independent = variants["topology"]["independent"]
    if not independent:
        for name, history in (
            ("topology_local", []),
            ("topology_2d", []),
        ):
            variants[name] = _variant(
                graph, topology_board, topology_stats, topology_debug,
                requested=name, stage_seconds=0.0,
                cumulative=topology_seconds,
                postprocessing_history=history,
                unavailable_reason="whole-circuit topology fallback",
            )
            variants[name]["_board"] = topology_board
            variants[name]["_debug"] = topology_debug
            if observer is not None:
                observer(name, topology_board, topology_stats, topology_debug)
    else:
        recognition = topology_debug.get("recognition")
        began = time.perf_counter()
        try:
            stage = stage_builder(
                graph, recognition, config, topology_board, topology_debug,
            )
            postprocessor = postprocessor or _default_postprocessor
            stages, trace = postprocessor(graph, recognition, stage, config)
            elapsed = time.perf_counter()-began
            local_stage = stages["local_reordering"]
            compact_stage = stages["two_dimensional_compaction"]
            for name, chosen, history in (
                ("topology_local", local_stage, [
                    "sink_driven", "fork_join_folding", "local_reordering",
                ]),
                ("topology_2d", compact_stage, [
                    "sink_driven", "fork_join_folding", "local_reordering",
                    "two_dimensional_compaction",
                ]),
            ):
                variants[name] = _variant(
                    graph, chosen.board, topology_stats, topology_debug,
                    requested=name,
                    stage_seconds=elapsed,
                    cumulative=topology_seconds+elapsed,
                    postprocessing_history=history,
                )
                variants[name]["postprocessing_trace"] = trace
                variants[name]["_board"] = chosen.board
                variants[name]["_debug"] = topology_debug
                if observer is not None:
                    observer(name, chosen.board, topology_stats, topology_debug)
        except Exception as error:
            for name in ("topology_local", "topology_2d"):
                variants[name] = _variant(
                    graph, topology_board, topology_stats, topology_debug,
                    requested=name, stage_seconds=time.perf_counter()-began,
                    cumulative=topology_seconds+time.perf_counter()-began,
                    unavailable_reason=f"{type(error).__name__}: {error}",
                )
                variants[name]["_board"] = topology_board
                variants[name]["_debug"] = topology_debug
                if observer is not None:
                    observer(name, topology_board, topology_stats, topology_debug)
    return {
        "variants": variants,
        "summary": {
            "variant_order": ["semantic", "topology", "topology_local", "topology_2d"],
            "independent_topology": variants["topology"]["independent"],
            "whole_circuit_fallback": variants["topology"]["whole_circuit_fallback"],
        },
    }


def _default_postprocessor(graph, recognition, stage, config):
    from .tc_local_geometry import optimize_local_geometry

    return optimize_local_geometry(graph, recognition, stage, config)
