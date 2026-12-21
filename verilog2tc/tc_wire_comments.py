"""Name routed electrical nets by their actual driver, after wire cleanup."""
from collections import defaultdict

from .tc_binary import build_nets
from .tc_geometry import layout_footprint
from .tc_validation import layout_components


def _alias(graph, source, buses):
    # A partial alias must not be used to name an entire physical word.
    aliases = defaultdict(list)
    for name, index, bit in graph.signal_bits.get(source, ()):
        if not name.startswith("__tc_hier_"):
            aliases[name].append((bit, index))
    width = graph.out_width(source)
    for name in sorted(aliases, key=lambda s: (len(s), s)):
        bits = sorted(aliases[name])
        if [b for b, _ in bits] != list(range(width)):
            continue
        lo, hi = bits[0][1], bits[-1][1]
        if width == 1:
            return f"{name}[{lo}]" if lo or name in buses else name
        step = 1 if hi > lo else -1
        if all(index == lo + bit * step for bit, index in bits):
            return f"{name}[{hi}:{lo}]"
    return None


def annotate_wires(graph, wires, drivers, port_names=None):
    """All branches share one comment. Crossings without junctions stay separate."""
    port_names = port_names or {}
    names = {}
    buses = {name for bits in graph.signal_bits.values() for name, index, _ in bits if index}
    for node in graph.nodes:
        if node["kind"] == "cc_output" and not node["label"].startswith("__tc_hier_"):
            names.setdefault(node["inputs"][0], node["label"])
    for net in build_nets(wires):
        sources = sorted(drivers[p] for p in net["endpoints"] if p in drivers)
        if not sources:
            # Leave invalid candidates to the normal electrical checks.
            continue
        source = sources[0]
        node = graph.nodes[source]
        label = node["label"]
        if label.startswith("__tc_hier_"):
            label = ""
        name = port_names.get(source)
        if not name and node["kind"] == "cc_input":
            name = label
        name = name or _alias(graph, source, buses) or names.get(source) or label
        if not name:
            name = f"{node['kind']}#{source}"
        comment = f"{name[:240]} ({graph.out_width(source)} bit)"
        for wire in net["wires"]:
            wire["comment"] = comment


def annotate_flat(graph, parts, wires, *, original_wires=None, generate=True):
    logical = layout_components(graph, parts)
    drivers = {}
    for i, part in enumerate(logical):
        pin = layout_footprint(part["kind"], part["pos"], part.get("rot", 0)).output
        if pin is not None:
            drivers[pin] = i
    if generate:
        annotate_wires(graph, wires, drivers)
    if original_wires is not None:
        # Fixed-placement rerouting can retain existing net comments by pin.
        saved = {}
        for net in build_nets(original_wires):
            comments = {w.get("comment") for w in net["wires"] if w.get("comment")}
            if len(comments) == 1:
                for point in net["endpoints"]:
                    if point in drivers:
                        saved[point] = next(iter(comments))
        for net in build_nets(wires):
            for point in net["endpoints"] & saved.keys():
                for wire in net["wires"]:
                    wire["comment"] = saved[point]
