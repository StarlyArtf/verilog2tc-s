"""Soft placement regions inferred from data pins, independent of electrical ownership."""

import heapq
from collections import defaultdict
from dataclasses import dataclass

from .tc_topology import instance_path


@dataclass(frozen=True)
class Region:
    kind: str
    members: tuple[int, ...]
    branches: tuple[int, ...]
    joins: tuple[int, ...]
    evidence: dict
    inputs: tuple[tuple[int, int, int, int, str], ...]
    outputs: tuple[tuple[int, int, int, int, str], ...]

    @property
    def id(self):
        return f"{self.kind}:{self.joins[0]}"

    def report(self, positions):
        def bounds(axis):
            values = [positions[n][axis] for n in self.members]
            return max(values) - min(values) + 1

        def pins(edges):
            return [dict(net=net, sink=node, pin=index, width=width, role=role)
                    for net, node, index, width, role in edges]

        return dict(id=self.id, kind=self.kind, nodes=self.members, branches=self.branches,
                    joins=self.joins, evidence=self.evidence, inputs=pins(self.inputs),
                    outputs=pins(self.outputs), span=[bounds(0), bounds(1)])


def _selection_trees(nodes, nets, muxes):
    """Partition MUXes at fanout boundaries. Select pins never become leaves."""
    parent = {}
    for node in muxes:
        if node in nets and len(nets[node].sinks) == 1:
            sink = nets[node].sinks[0]
            if sink.node in muxes and sink.role == "DATA":
                parent[node] = sink.node
    for root in sorted(muxes - parent.keys()):
        leaves = []
        depth = {root: 0}
        pending = [root]
        while pending:
            node = pending.pop()
            for src in nodes[node]["inputs"][1:]:
                if parent.get(src) == node:
                    depth[src] = depth[node] + 1
                    pending.append(src)
                else:
                    leaves.append((src, node))
        yield parent, depth, leaves


def _join_nodes(parent, depth, sinks):
    """Merge the deepest paths first. Never walk above the common join."""
    tree = set(sinks)
    pending = [(-depth[n], n) for n in tree]
    heapq.heapify(pending)
    while len(pending) > 1:
        _, node = heapq.heappop(pending)
        ancestor = parent[node]
        if ancestor not in tree:
            tree.add(ancestor)
            heapq.heappush(pending, (-depth[ancestor], ancestor))
    return tree


def infer_regions(graph, nets, roles, mux_kinds, *, use_provenance=True):
    nodes = graph.nodes
    muxes = {n["id"] for n in nodes if n["kind"] in mux_kinds}
    if not muxes:
        return ()
    incoming = defaultdict(list)
    for net in nets.values():
        for pin in net.sinks:
            incoming[pin.node].append((net.id, pin.node, pin.index, pin.width, pin.role))

    def exclusive(n):
        return len(nets[n].sinks) == 1

    def data(n):
        return [src for src, _, _, _, role in incoming[n]
                if role == "DATA" and roles[src] != "constant"]

    def operand(n):
        # A slice of a shared operand still refers to the same source bus.
        if roles[n] == "width_adapter" or nodes[n]["kind"] == "neg":
            sources = data(n)
            if len(sources) == 1:
                return sources[0]
        return n

    proposals = []
    banks = defaultdict(set)
    for parent, depth, leaves in _selection_trees(nodes, nets, muxes):
        parallel = defaultdict(list)
        reads = defaultdict(dict)
        for leaf, sink in leaves:
            if nodes[leaf]["kind"] in {"register_bit", "register_word"}:
                _, write = nodes[leaf]["inputs"]
                if roles[write] != "constant":
                    reads[nodes[leaf]["kind"], nodes[leaf]["out_bits"], write][leaf] = sink
                continue
            node = leaf
            adapters = []
            while roles[node] == "width_adapter" and exclusive(node):
                sources = data(node)
                if len(sources) != 1:
                    break
                adapters.append(node)
                node = sources[0]
            if roles[node] != "compute" or not exclusive(node):
                continue
            sources = data(node)
            operands = tuple(sorted({operand(n) for n in sources}))
            if len(operands) != 2:
                continue
            parallel[operands, nodes[leaf]["out_bits"]].append((node, sink, adapters))

        for (operands, width), paths in parallel.items():
            if len(paths) < 2:
                continue
            branches = tuple(sorted(n for n, _, _ in paths))
            joins = _join_nodes(parent, depth, [sink for _, sink, _ in paths])
            adapters = {n for _, _, group in paths for n in group}
            proposals.append(("parallel_select", branches, joins, adapters,
                              dict(shared_operands=operands, result_width=width,
                                   exclusive_adapters=sorted(adapters))))
        for (_, width, write), readers in reads.items():
            regs = tuple(sorted(readers))
            enables = {nodes[n]["inputs"][0] for n in regs}
            if len(regs) >= 2 and len(enables) == len(regs):
                banks[regs, write, width].update(_join_nodes(parent, depth, readers.values()))

    for (regs, write, width), joins in banks.items():
        proposals.append(("storage_access", regs, joins, set(),
                          dict(shared_write=write, distinct_enables=len(regs), word_width=width)))

    # A common origin can break ties, but cannot create a group. Shared sources
    # and controls stay outside. Never assign one join to two physical groups.
    def priority(proposal):
        kind, branches, joins, _, evidence = proposal
        paths = {instance_path(graph, n) for n in branches} if use_provenance else set()
        common = len(paths) == 1 and () not in paths
        evidence["shared_instance"] = common
        return -len(branches), not common, len(joins), kind, branches

    claimed = set()
    regions = []
    for kind, branches, joins, adapters, evidence in sorted(proposals, key=priority):
        members = set(branches) | joins | adapters
        if not claimed.isdisjoint(members):
            continue
        inputs = tuple(sorted(e for n in members for e in incoming[n] if e[0] not in members))
        outputs = tuple(sorted((n, p.node, p.index, p.width, p.role)
                               for n in members if n in nets for p in nets[n].sinks
                               if p.node not in members))
        regions.append(Region(kind, tuple(sorted(members)), branches, tuple(sorted(joins)),
                              evidence, inputs, outputs))
        claimed.update(members)
    return tuple(regions)


def region_neighbors(recognition):
    """Only direct, internal data links influence pin-placement ties."""
    neighbors = defaultdict(set)
    for region in recognition.regions:
        members = set(region.members)
        for node in members:
            net = recognition.nets.get(node)
            if net:
                for pin in net.sinks:
                    if pin.role == "DATA" and pin.node in members:
                        neighbors[node].add(pin.node)
                        neighbors[pin.node].add(node)
    return neighbors


def local_distance(node, point, positions, neighbors):
    x, y = point
    return sum(abs(x-positions[n][0]) + abs(y-positions[n][1])
               for n in neighbors.get(node, ()) if n in positions)
