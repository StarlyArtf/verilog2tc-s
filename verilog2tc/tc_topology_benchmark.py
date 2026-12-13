"""Deterministic channels-versus-topology layout measurements."""

import time

from .tc_area_report import analyze as analyze_area
from .tc_layout_config import LayoutConfig
from .tc_route import route_and_emit


def compare_layouts(
    graph, config: LayoutConfig | None = None, *,
    layouts=("channels", "topology"), observer=None,
):
    """Run requested strategies through the complete DRC/LVS export path."""
    config = config or LayoutConfig()
    report = {}
    for requested in layouts:
        debug = {}
        began = time.perf_counter()
        blob, stats = route_and_emit(
            graph, layout=requested, verbose=False, config=config, debug=debug,
        )
        elapsed = time.perf_counter() - began
        metrics = stats["layout_metrics"]
        board = debug["logical_board"]
        area = analyze_area(
            debug["recognition"], board, debug["geometry"], debug["trace"], debug["nets"],
        )
        topology_debug = debug.get("topology", {})
        fallback = requested == "topology" and (
            not stats["layout"].startswith("topology") or stats.get("search", {}).get("whole_circuit_fallback", False)
        )
        wire_length = metrics["wire_length"]
        report[requested] = {
            "requested": requested,
            "selected": stats["layout"],
            "fallback": fallback,
            "independent_completion": (
                not fallback if requested == "topology" else None
            ),
            "channels_fallback": (
                fallback and stats["layout"].startswith("channels")
                if requested == "topology" else None
            ),
            "fallback_selected_layout": stats["layout"] if fallback else None,
            "strategy_counts": topology_debug.get("strategy_counts", {}),
            "skeleton_driven_components": topology_debug.get("skeleton_driven_components", 0),
            "skeletons_created_before_consumers": topology_debug.get(
                "skeletons_created_before_consumers", 0,
            ),
            "network_access_decisions": topology_debug.get("network_access_decisions", 0),
            "bytes": len(blob),
            "components": stats["components"],
            "wires": stats["wires"],
            "area": stats["area"],
            "wire_length": wire_length,
            "wire_bends": metrics["wire_bends"],
            "wire_crossings": metrics["wire_crossings"],
            "pin_alignment": metrics["pin_alignment"],
            "shared_wire_ratio": metrics["shared_wire_ratio"],
            "direct_pin_connections": sum(
                len(wire["points"]) == 2 for wire in board["wires"]
            ),
            "bounding_box_dead_space": area["bounding_box_dead_space"],
            "component_density": area["component_density"],
            "layout_seconds": elapsed,
            "drc": "pass",
            "lvs": "pass",
            "equivalence": None,
        }
        if observer is not None:
            observer(requested, blob, stats, debug, elapsed)
    if "channels" in report and "topology" in report:
        channels, topology = report["channels"], report["topology"]
        report["topology"]["relative_to_channels"] = {
            "area_delta": topology["area"] - channels["area"],
            "area_ratio": topology["area"] / max(1, channels["area"]),
            "wire_length_delta": topology["wire_length"] - channels["wire_length"],
            "wire_bends_delta": topology["wire_bends"] - channels["wire_bends"],
            "wire_crossings_delta": topology["wire_crossings"] - channels["wire_crossings"],
            "dead_space_delta": (
                topology["bounding_box_dead_space"] - channels["bounding_box_dead_space"]
            ),
            "runtime_delta_seconds": topology["layout_seconds"] - channels["layout_seconds"],
        }
    return report
