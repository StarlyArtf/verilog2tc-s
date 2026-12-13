"""Deterministic selection of existing placement backends under one search policy."""

from dataclasses import dataclass
import math

from .tc_search_budget import timed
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


def search_plan(graph, recognition, config, mode, fallback):
    """Effort controls successful alternatives. Failed trials never count as wins."""
    size = len(graph.nodes)
    small = size <= config.topology.flat_leaf_component_limit
    features = network_features(graph, recognition, config)
    rigid = any(s.kind in {"register_bank", "carry_chain", "repeat", "mux_tree"}
                for s in recognition.structures)
    if mode == "pcl":
        return SearchPlan(
            ("pcl",), 1,
            "Producer-Consumer Layout trunks and ordered taps",
            features,
        )
    if mode in {"blackbox", "blackbox-extreme"}:
        if any(n["kind"] in ("sram", "sram_bank") for n in graph.nodes):
            raise ValueError("Blackbox cannot pack native SRAM stacks. Use channels.")
        return SearchPlan((mode,), 1, "area-first packing with fixed peripheral ports", features)
    if any(n["kind"] in ("sram", "sram_bank") for n in graph.nodes):
        if any(n["kind"] == DECODER_PIN for n in graph.nodes):
            raise ValueError("Native RAM and fused multi-output decoders cannot share a channel plan")
        if mode not in {"auto", "channels"} and fallback != "adaptive":
            raise ValueError("Native RAM stacks require channel placement")
        return SearchPlan(
            ("channels",), 1, "native SRAM stack and aligned port rails", features,
        )
    if any(n["kind"] == DECODER_PIN for n in graph.nodes):
        if mode not in {"auto", "constructive"} and fallback != "adaptive":
            raise ValueError("Native multi-output pins require constructive placement")
        return SearchPlan(
            ("constructive",), 1, "native multi-output pin ownership", features,
        )

    if mode != "auto":
        engines = [mode]
        if fallback == "adaptive":
            engines.extend(("semantic", "channels") if small else ("channels", "semantic"))
            if small:
                engines.append("maze")
        return SearchPlan(
            tuple(dict.fromkeys(engines)), 1, "explicit placement backend", features,
        )

    regions = list(selected_regions(recognition.root))
    mixed = any(s.kind in RIGID for s in regions) and any(s.kind not in RIGID for s in regions)
    if config.effort == "fast":
        engines = ("channels", "semantic") if not small or rigid else ("maze", "channels")
        reason = "single low-cost solution"
    elif mixed:
        engines = ("channels", "topology", "semantic")
        reason = "shared grid for rigid and flexible regions"
    elif small:
        engines = ("topology", "semantic", "constructive", "channels", "maze")
        reason = "local patterns and pin growth"
    elif ((features["high_fanout_nets"] >= 2 or features["max_fanout"] >= 12)
          and features["fanout_pressure"] >= .08
          and features["combinational_fraction"] >= .8
          and features["rigid_component_fraction"] < .15
          and features["routing_search_budget"] >= features["minimum_maze_budget"]):
        # Detailed search is worthwhile when a large flat design concentrates
        # connectivity in a few shared networks and enough budget is available.
        engines = ("maze", "channels", "topology", "semantic")
        reason = "large combinational shared-fanout pressure"
    elif features["rigid_component_fraction"] >= .25:
        engines = ("topology", "channels", "semantic")
        reason = "rigid repeated structure dominates placement"
    else:
        # A large flat design should not pay for a whole-board beam or maze.
        engines = ("channels", "semantic", "topology")
        reason = "bounded column folding for large designs"
    if config.effort == "thorough" and rigid and not mixed:
        engines = ("topology", "semantic", "channels", "constructive") if small else (
            "channels", "topology", "semantic")
    if fallback != "adaptive":
        engines = engines[:1]
    compare = {"fast": 1, "normal": 1, "thorough": 3 if small else 2}[config.effort]
    # Mixed rigid/flexible circuits need at least two backbones: channels
    # protects local templates, while topology often provides the better
    # pin-driven frame. Local portfolio trials then refine the winner.
    if mixed and config.effort == "normal":
        compare = max(compare, 2)
    return SearchPlan(engines, min(compare, len(engines)), reason, features)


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
