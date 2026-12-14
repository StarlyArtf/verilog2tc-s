"""Partition a legalized TC netlist into bounded combinational custom components."""

from dataclasses import dataclass

from .tc_ir import TCNetlist
from .tc_primitives import DECODER_PIN, DECODER_PINS, STATE_PORTS, live_inputs


# Budget the core and pin escape wiring separately. The package renderer
# enforces the actual Foundry pin limit and canvas dimensions.
_MIN_NODES = 16
_MAX_NODES = 96
_MAX_PORTS_PER_SIDE = 24
_ROOT_KINDS = {
    "cc_input", "cc_output", "constant", "on", "off",
    "sram_bank", "sram_read", DECODER_PIN, *DECODER_PINS, *STATE_PORTS,
}


@dataclass
class Partition:
    graph: TCNetlist
    proxies: dict[str, str]


def _cuts(graph):
    users = [set() for _ in graph.nodes]
    for node in graph.nodes:
        for source in node["inputs"]:
            users[source].add(node["id"])

    runs = [[]]
    for nid in graph.topo_order():
        node = graph.nodes[nid]
        if node["kind"] not in _ROOT_KINDS:
            runs[-1].append(nid)
        elif runs[-1] and node["kind"] != "cc_output" and live_inputs(node):
            # A root combinational node between two parts of a partition
            # could make the custom component feed back through itself.
            runs.append([])

    for run in runs:
        start = 0
        while start + _MIN_NODES <= len(run):
            members = set()
            inputs = set()
            outputs = set()
            best = None
            for end in range(start, min(start + _MAX_NODES, len(run))):
                nid = run[end]
                members.add(nid)
                inputs.update(source for source in graph.nodes[nid]["inputs"] if source not in members)
                for source in graph.nodes[nid]["inputs"]:
                    if source in outputs and users[source] <= members:
                        outputs.remove(source)
                if users[nid] - members:
                    outputs.add(nid)

                count = end - start + 1
                pins = len(inputs) + len(outputs)
                if (count < _MIN_NODES or not outputs or pins >= count
                        or max(len(inputs), len(outputs)) > _MAX_PORTS_PER_SIDE):
                    continue
                score = (pins / count, -count)
                if best is None or score < best[0]:
                    best = score, end, sorted(inputs), sorted(outputs)
            if best is None:
                start += 1
            else:
                _, end, inputs, outputs = best
                yield run[start:end + 1], inputs, outputs
                start = end + 1


def _copy_nodes(source, target, members, mapping):
    for nid in members:
        node = source.nodes[nid]
        mapping[nid] = target._add(
            node["kind"], node["bits"], [], node["settings"], node["label"],
            node["custom_string"], out_bits=node["out_bits"],
        )

    for nid in members:
        new = mapping[nid]
        target.nodes[new]["inputs"] = [mapping[src] for src in source.nodes[nid]["inputs"]]
        for attr in ("signal_bits", "instance_paths", "provenance", "net_hints"):
            original = getattr(source, attr)
            if nid in original:
                getattr(target, attr)[new] = original[nid]


def partition_netlist(graph):
    cuts = list(_cuts(graph))
    if not cuts:
        return graph, []

    root = TCNetlist(graph.name)
    root.port_bundles = graph.port_bundles.copy()
    root.optimizer_report = graph.optimizer_report.copy()
    root.module_hints = graph.module_hints.copy()
    occupied = set(root.port_bundles) | {n["label"] for n in graph.nodes}
    mapping = {}
    partitions = []
    pending_inputs = []
    internal = set()

    for number, (members, inputs, outputs) in enumerate(cuts, 1):
        name = f"folded_{number:03d}"
        if name == graph.name:
            name += "_part"
        child = TCNetlist(name)
        internal.update(members)
        proxies = {}
        child_map = {}
        for direction, boundary in (("input", inputs), ("output", outputs)):
            for index, source in enumerate(boundary, 1):
                port = f"{direction}_{index:02d}"
                proxy = f"__tc_auto_{name}_{port}"
                while proxy in occupied:
                    proxy += "_"
                occupied.add(proxy)
                proxies[port] = proxy
                if direction == "input":
                    child_map[source] = child.cc_input(graph.out_width(source), port)
                    pending_inputs.append((source, proxy))
                else:
                    mapping[source] = root.cc_input(graph.out_width(source), proxy)
        _copy_nodes(graph, child, members, child_map)
        for index, source in enumerate(outputs, 1):
            child.cc_output(child_map[source], graph.out_width(source), f"output_{index:02d}")
        child.validate_physical_widths()
        partitions.append(Partition(child, proxies))

    _copy_nodes(graph, root, [n["id"] for n in graph.nodes if n["id"] not in internal], mapping)
    for source, proxy in pending_inputs:
        root.cc_output(mapping[source], graph.out_width(source), proxy)
    root.validate_physical_widths()
    return root, partitions
