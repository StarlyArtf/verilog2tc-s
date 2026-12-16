"""Simulation search over fixed-width register and counter state."""
from collections import Counter

from .tc_primitives import live_inputs
from .tc_wide import PHYSICAL_WORD_WIDTH as WORD

REGS = {"register_bit", "register_word"}
STATE = REGS | {"counter"}


def _protected(g):
    keep = set(g.net_hints)
    for tree in g.mux_lowerings.values():
        for step in tree.steps:
            keep.update((*step.inputs, step.component, step.output))
    for group in g.chunk_lowerings.values():
        for chunk in group.chunks:
            keep.update((*chunk.components, chunk.result, chunk.control_in, chunk.control_out))
    return keep


def _depends_on(g, sources, targets):
    """Return whether current-cycle combinational inputs reach any target state."""
    pending = list(sources)
    seen = set()
    while pending:
        node = pending.pop()
        if node in targets:
            return True
        if node in seen:
            continue
        seen.add(node)
        pending.extend(live_inputs(g.nodes[node]))
    return False


def _pack(g, uses, pure, keep, stats):
    """Replace a private register Q concat with one wider, equivalent register."""
    bundles = {}
    roots = {}
    for i in g.topo_order():
        node = g.nodes[i]
        if i in keep:
            continue
        if node["kind"] in REGS and uses[i] == 1:
            enable, data = node["inputs"]
            if (g.out_width(data) == node["bits"]
                    and not g.nodes[data]["kind"].startswith("switch_")):
                bundles[i] = enable, [data], frozenset((i,))
        elif node["kind"] == "concatenator_2" and i in pure:
            low = node["inputs"][0]
            high = node["inputs"][1]
            if low not in bundles or high not in bundles:
                continue
            if uses[low] != 1 or uses[high] != 1 or g.out_width(i) > WORD:
                continue
            path = (g.instance_paths.get(low), g.instance_paths.get(high),
                    g.instance_paths.get(i))
            if path[0] != path[1] or path[0] != path[2]:
                continue
            enable, low_data, low_members = bundles[low]
            other, high_data, high_members = bundles[high]
            if enable != other or low_members & high_members:
                continue
            bundles[i] = (enable, low_data + high_data, low_members | high_members)
            roots.pop(low, None)
            roots.pop(high, None)
            roots[i] = bundles[i]

    replacements = {}
    for root, (enable, data, members) in roots.items():
        # The replacement must use only inputs that remain available after the
        # old registers disappear. In particular, Q-feedback (q <= q + 1)
        # cannot be packed by reading the old Qs from a different, wider state.
        if _depends_on(g, [enable, *data], members):
            continue
        replacements[root] = g.register(
            g.out_width(root), enable, g.concat_many(data), g.nodes[root]["label"]
        )
        stats["registers_saved"] += len(members) - 1
    if not replacements:
        return g, False
    return g.prune_unused(
        replacements=replacements,
        placement_order={new: old for old, new in replacements.items()},
    ), True


def _fold_write_enable(g, node, stats):
    """Remove a hold MUX from a register's D path when its select is redundant."""
    kind = node["kind"]
    if kind not in STATE:
        return False
    enable, data = node["inputs"]
    if g.out_width(data) != node["bits"]:
        return False
    source = g.nodes[data]
    if source["kind"] not in ("mux_word", "mux_bit"):
        return False
    select, low, high = source["inputs"]
    if any(g.nodes[src]["kind"].startswith("switch_") for src in source["inputs"]):
        return False

    # D is only captured when the write/overwrite enable is asserted, so
    # mux(en, low, high) stores high whenever either enable is active.
    if select == enable:
        replacement = high
    elif kind in REGS and node["id"] in (low, high):
        # A hold arm can be folded into the actual write condition. Counters
        # do not hold when overwrite is inactive, so this case excludes them.
        held_low = low == node["id"]
        replacement = high if held_low else low
    else:
        return False
    if g.out_width(replacement) != node["bits"]:
        return False
    if select != enable:
        enable = g.and1(enable, select if held_low else g.not1(select))
    node["inputs"] = [enable, replacement]
    stats["write_muxes_folded"] += 1
    return True


def _native_counter(g, node, uses, stats):
    """Use a native counter for an otherwise private enabled increment."""
    if (node["kind"] != "register_word" or node["bits"] < 2
            or node["bits"] > WORD):
        return False
    q = node["id"]
    enable, data = node["inputs"]
    source = g.nodes[data]
    if (uses[data] != 1 or source["kind"] != "inc"
            or source["inputs"] != [q] or g.out_width(data) != node["bits"]):
        return False
    node["kind"] = "counter"
    if g._const_value(enable) == 1:
        g.wire_counter(q, g.const(0, 1), g.const(0, node["bits"]))
    else:
        # TC counters increment by default and overwrite when enabled. Store
        # the old value on every stalled cycle to reproduce an enabled register.
        g.wire_counter(q, g.not1(enable), q)
    stats["native_counters"] += 1
    return True


def rewrite_state(g, strategy, stats):
    """Try a private-copy rewrite; RAM ports, switches and placement stay put."""
    keep = _protected(g)
    pure = set(g._comb_cache.values()) - keep
    uses = Counter(src for node in g.nodes for src in node["inputs"])
    if strategy == "pack":
        return _pack(g, uses, pure, keep, stats)
    if strategy not in ("enable", "counter"):
        raise ValueError(f"Unknown state strategy: {strategy}")

    changed = False
    for node in list(g.nodes):
        q = node["id"]
        if q in keep or node["kind"] not in STATE:
            continue
        if strategy == "enable":
            changed = _fold_write_enable(g, node, stats) or changed
        else:
            changed = _native_counter(g, node, uses, stats) or changed
    return (g.prune_unused(), True) if changed else (g, False)
