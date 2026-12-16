"""TC-specific structural proxies and measured layout selection."""
from collections import Counter
from functools import lru_cache

from .tc_logic import logic_depth
from .tc_pin_planner import movement_key
from .tc_player_cost import estimate
from .tc_primitives import BODY_BOX, EXTRA_KEEPOUT, DECODER_PIN, wire_inputs


PROFILES = {3: "balanced", "s": "size", "fast": "simulation"}


def parse_level(value):
    if isinstance(value, str) and value in ("0", "1", "2", "3"):
        return int(value)
    if value in (0, 1, 2, 3, "s", "fast"):
        return value
    raise ValueError("TC optimization level must be 0, 1, 2, 3, s or fast")


@lru_cache(maxsize=None)
def device(kind):
    """Return element count, occupied cells and relative work (not CPU cycles)."""
    if kind == DECODER_PIN:
        return (0, 0, 0)
    x0, x1, y0, y1 = BODY_BOX[kind]
    area = (x1-x0+1)*(y1-y0+1) + len(EXTRA_KEEPOUT.get(kind, ()))
    if kind in ("constant", "on", "off", "cc_input", "cc_output", "sram_bank"):
        work = 0
    elif kind in ("div", "mod"):
        work = 12
    elif kind in ("sram_read", "sram_write", "mul"):
        work = 3
    elif kind == "sram":
        work = 6
    elif kind.startswith(("nand_", "nor_", "xnor_", "register_")) or kind in (
            "mux_word", "and_3_bit", "or_3_bit", "concatenator_2", "static_indexer"):
        work = 2
    else:
        work = 1
    return (3 if kind == "sram" else 1, area, work)


def measure(graph, *, player=True):
    nodes = graph.nodes
    counts = Counter(n["kind"] for n in nodes)
    parts, area, work = (sum(device(k)[j]*qty for k, qty in counts.items()) for j in range(3))
    loads = Counter(x for n in nodes for x in wire_inputs(n))
    return dict(parts=parts, cells=area, work=work, depth=logic_depth(graph),
                excess_loads=sum(max(0, n-4) for n in loads.values()),
                pins=sum(loads.values()), **({"player": estimate(graph)} if player else {}))


def local_weight(kind, profile):
    parts, area, work = device(kind)
    if profile == "size":
        return 100*parts + area
    if profile == "simulation":
        return 10*work + parts
    return 10*parts + area + 3*work


def score(m, profile, layout=None):
    """Lexicographic objectives. Global counts charge shared nodes only once."""
    n, cells, work, depth = (m[k] for k in ("parts", "cells", "work", "depth"))
    pressure = m["pins"] + 2*m["excess_loads"]
    area = wire = crossings = 0
    if layout is not None:
        area, wire, crossings = (layout[k] for k in ("area", "wire_length", "wire_crossings"))
    if profile == "size":
        return n, area, cells, depth, pressure, wire
    if profile == "simulation":
        player = m["player"]
        fdp = player.get("fdp", {}) if m.get("joint") else {}
        return (player.get("work", work), -fdp.get("score", 0),
                -player.get("lcm", {}).get("work", 0), -fdp.get("linked_work", 0),
                -player.get("sinkable", 0), depth, n, pressure, wire, crossings)
    value = (100*n + 2*cells + 25*work + 180*depth + 5*pressure
             + area//30 + wire//5 + crossings)
    return value, n, depth, work


def select_layout(graph, route):
    """Try the searched DAG and its O2 parent with independent routing state."""
    parent = getattr(graph, "layout_baseline", None)
    if parent is None:
        return graph, *route(graph)
    report = graph.optimizer_report
    profile = report["search"]["profile"]
    attempts, successes = [], []
    for tag, candidate in (("O2", parent), ("search", graph)):
        try:
            blob, stats, debug = route(candidate)
        except (ValueError, AssertionError, RuntimeError) as exc:
            attempts.append(dict(candidate=tag, error=str(exc)))
            if not successes and tag == "search":
                raise
            continue
        metrics = stats["layout_metrics"]
        physical = dict(area=stats["area"], wire_length=metrics["wire_length"],
                        wire_crossings=metrics["wire_crossings"])
        key = movement_key(metrics) + score(candidate.optimizer_report["cost"], profile, physical)
        attempts.append(dict(candidate=tag, score=key, **physical))
        successes.append((key, tag, candidate, blob, stats, debug))
    _, tag, selected, blob, stats, debug = min(successes, key=lambda row: row[0])
    selected.optimizer_report = dict(selected.optimizer_report, level=report["level"],
                                     search=report["search"], layouts=attempts, selected=tag)
    return selected, blob, stats, debug
