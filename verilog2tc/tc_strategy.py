"""Deterministic selection of existing placement backends under one search policy."""

from dataclasses import dataclass
import math

from .tc_search_budget import timed
from .tc_layout_config import LAYOUT_MODES, canonical_layout
from .tc_primitives import DECODER_PIN, SEQ_KINDS
from .tc_regions import RIGID, selected_regions
from .tc_layout_metrics import placement_cost
from .tc_topology import HIGH_FANOUT


@dataclass(frozen=True)
class SearchPlan:
    engines: tuple[str, ...]
    compare: int
    reason: str
    features: dict | None = None
    pcl_columns: bool = False


def network_features(graph, recognition, config):
    """Summarize netlist pressure without assigning design-specific rules."""
    internal = {
        node["id"] for node in graph.nodes
        if node["kind"] not in {"cc_input", "cc_output", "cc_input_buffer"}
    }
    movable = {
        node["id"] for node in graph.nodes
        if node["kind"] not in {"cc_input", "cc_output"}
    }
    fanouts = {
        net_id: len(net.sinks)
        for net_id, net in recognition.nets.items()
        if net_id in internal
    }
    shared = [fanout for fanout in fanouts.values() if fanout > 1]
    high_fanout = [fanout for fanout in fanouts.values() if fanout >= HIGH_FANOUT]
    pins = sum(fanouts.values())
    rigid_nodes = {
        node
        for item in selected_regions(recognition.root) if item.kind in RIGID
        for node in item.nodes
    }
    sequential = sum(graph.nodes[node]["kind"] in SEQ_KINDS for node in movable)
    pressure = sum(max(0, fanout-HIGH_FANOUT+1) for fanout in fanouts.values())
    result = {
        "component_count": len(graph.nodes),
        "physical_net_count": len(fanouts),
        "pin_density": pins / max(1, len(movable)),
        "max_fanout": max(fanouts.values(), default=0),
        "high_fanout_nets": len(high_fanout),
        "shared_internal_nets": len(shared),
        "fanout_pressure": pressure / max(1, len(movable)),
        "combinational_fraction": (
            1 - sequential / len(movable) if movable else 1.0
        ),
        "rigid_component_fraction": len(rigid_nodes) / max(1, len(movable)),
        "routing_search_budget": config.optimization.routing_search_budget,
    }
    result["minimum_maze_budget"] = max(
        16000, 96 * result["component_count"],
    )
    return result


def search_plan(graph, recognition, config, mode, fallback, *, reserve_tracks=False):
    """Effort controls successful alternatives. Failed trials never count as wins."""
    size = len(graph.nodes)
    small = size <= config.topology.flat_leaf_component_limit
    features = network_features(graph, recognition, config)
    if canonical_layout(mode) not in LAYOUT_MODES:
        raise ValueError(f"Unknown layout mode: {mode}")
    ram = any(n["kind"] in ("sram", "sram_bank") for n in graph.nodes)
    decoder = any(n["kind"] == DECODER_PIN for n in graph.nodes)
    if reserve_tracks:
        if mode not in ("pcl", "channels"):
            raise ValueError("Track reservation requires pcl")
        return SearchPlan(("pcl",), 1, "reserved routing tracks", features, pcl_columns=True)
    if mode == "pcl-ex":
        if ram:
            raise ValueError("PCL-ex cannot pack native SRAM stacks. Use pcl.")
        return SearchPlan((mode,), 1, "PCL-guided area-first pass-through packing", features)
    if mode == "channels":
        # Compatibility for older Python callers and benchmark baselines.
        return SearchPlan(("pcl",), 1, "PCL column placement", features, pcl_columns=True)
    if mode == "pcl":
        return SearchPlan(("pcl",), 1, "Producer-Consumer Layout trunks and ordered taps", features)
    if ram or decoder:
        if fallback != "adaptive":
            raise ValueError("Native RAM stacks and multi-output pins require PCL placement")
        return SearchPlan(("pcl",), 1, "native memory and decoder pin ownership", features,
                          pcl_columns=not (ram and decoder))

    engines = [mode]
    if fallback == "adaptive":
        engines.append("pcl")
        if small and mode != "maze":
            engines.append("maze")
    return SearchPlan(tuple(engines), 1, "explicit placement backend", features, pcl_columns=True)


def candidate_cost(metrics, config, component_count):
    """Use the same objective inside a backend and across readback boards."""
    objective = "hierarchical" if config.organization == "hierarchical" else config.objective
    cost = placement_cost(metrics, objective, component_count,
                          weights=config.optimization.layout_weights)
    weight = 0.5 if objective == "compact" else 2
    # Full physical comparisons include pressure before sorting, rather than
    # using it only to break exact wire-length ties. Cheap trials may omit it.
    pressure = metrics.get("congestion")
    if pressure:
        cost += pressure["max_pressure"] + pressure["mean_pressure"]
        cost += (pressure["hot_bucket_count"] + pressure["channel_overflow_count"]) / max(1, component_count)
    return math.log1p(cost) + weight*metrics["semantic_score"]


def quality(stats, config):
    metrics = stats["layout_metrics"]
    return (metrics["mandatory_invariant_failures"],
            candidate_cost(metrics, config, stats["components"]),
            stats["canvas"]["area"], stats["layout"])


@timed("placement")
def structured_columns(graph, recognition, config, count):
    """Reserve rigid regions before folding the remaining logic into columns."""
    from collections import defaultdict
    from .tc_floorplan import Floorplan, Grammar
    from .tc_layout_invariants import check_invariants, mandatory_failures
    from .tc_place import place_compact_grid

    def regions(item):
        if item.kind in RIGID:
            yield item
        else:
            for child in item.children:
                yield from regions(child)

    groups = list(regions(recognition.root))
    if not groups:
        return None
    grammar = Grammar(graph, recognition, config, orientation="wide", compact=True)
    boxes = [grammar.layout(item).slots for item in groups]
    reserved = set().union(*boxes)
    columns = defaultdict(list)
    for node, (x, y) in place_compact_grid(graph, cols_target=count, pitch_y=8).items():
        if node not in reserved:
            columns[x].append((y, node))
    for x, members in sorted(columns.items()):
        column = {n: (0, i) for i, (_, n) in enumerate(sorted(members))}
        if graph.nodes[members[0][1]]["kind"] == "cc_input":
            boxes.insert(0, column)
        else:
            boxes.append(column)

    plan = Floorplan({}, {}, {}, {}, [], [], [])
    height = max(len({y for x, y in box.values()}) for box in boxes)
    left = 0
    for box in boxes:
        xs, ys = (sorted(set(coords)) for coords in zip(*box.values()))
        top = (height-len(ys))//2
        col = {x: left+i for i, x in enumerate(xs)}
        row = {y: top+i for i, y in enumerate(ys)}
        plan.slots.update({n: (col[x], row[y]) for n, (x, y) in box.items()})
        if reserved.intersection(box):
            plan.equidistant_x.append(list(range(left, left+len(xs))))
            plan.equidistant_y.append(list(range(top, top+len(ys)-1)))
        left += len(xs)
    if mandatory_failures(check_invariants(graph, recognition, plan.slots)):
        raise RuntimeError("Folded columns violate rigid region geometry")
    return plan
