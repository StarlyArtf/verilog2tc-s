"""Immutable physical macro ownership, geometry and recursive flattening."""

from collections import defaultdict
from dataclasses import dataclass

from .tc_affinity import AffinityLevel, build_affinity_plan
from .tc_geometry import transform
from .tc_physical_geometry import capture_geometry, wire_edges
from .tc_primitives import DECODER_PIN
from .tc_topology import analyze_nets


@dataclass(frozen=True)
class Transform:
    offset: tuple[int, int] = (0, 0)
    rotation: int = 0

    def __post_init__(self):
        if self.rotation not in (0, 1, 2, 3):
            raise ValueError("Only TC quarter-turn rotations are supported")

    def point(self, value):
        return transform(value, self.offset, self.rotation)

    def compose(self, child):
        return Transform(self.point(child.offset), (self.rotation + child.rotation) % 4)


@dataclass(frozen=True)
class PhysicalMacro:
    id: str
    kind: str
    leaves: frozenset[int]
    children: tuple["PhysicalMacro", ...] = ()
    constraints: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()

    def __post_init__(self):
        if self.children:
            children = [node for child in self.children for node in child.leaves]
            if len(set(children)) != len(children) or self.leaves != set(children):
                raise ValueError("Sibling macros must partition physical ownership")
        elif len(self.leaves) != 1:
            raise ValueError("A primitive macro owns one physical component")


@dataclass(frozen=True)
class MacroBoundaryPort:
    net_id: int
    role: str
    width: int
    internal_pins: tuple[tuple[int, int], ...]
    access: tuple
    bit_order: tuple


@dataclass(frozen=True)
class PhysicalMacroVariant:
    id: str
    macro: PhysicalMacro
    placements: tuple = ()
    children: tuple = ()
    routes: tuple = ()
    ports: tuple[MacroBoundaryPort, ...] = ()
    state: str = "unrouted"
    obligations: tuple = ()
    spacing: tuple = ()


def flatten_variant(variant, pose=Transform()):
    positions, rotations, wires = {}, {}, []
    active = set()
    seen_segments = set()

    def visit(item, frame):
        identity = id(item)
        if identity in active:
            raise ValueError("Cyclic physical macro containment")
        active.add(identity)
        for node, point, rotation in item.placements:
            if node in positions:
                raise ValueError(f"Duplicate physical component {node}")
            positions[node] = frame.point(point)
            rotations[node] = (frame.rotation + rotation) % 4
        for child, relative in item.children:
            visit(child, frame.compose(relative))
        for net, line in item.routes:
            points = tuple(frame.point(point) for point in line)
            edges = {(owner, *sorted((start, end))) for owner, start, end
                     in wire_edges(({"net_id": net, "points": points},))}
            if seen_segments & edges:
                raise ValueError(f"Repeated routed segment for net {net}")
            seen_segments.update(edges)
            wires.append({"net_id": net, "start": points[0], "end": points[-1],
                          "points": points, "color": 4, "comment": ""})
        active.remove(identity)

    visit(variant, pose)
    if positions.keys() != variant.macro.leaves:
        raise ValueError("Flattened placements disagree with macro ownership")
    return positions, rotations, wires


def net_partition(macro, nets):
    internal, boundary = [], []
    for net in nets.values():
        terminals = {net.driver.node, *(pin.node for pin in net.sinks)}
        if terminals <= macro.leaves:
            internal.append(net.id)
        elif terminals & macro.leaves:
            boundary.append(net.id)
    return frozenset(internal), frozenset(boundary)


def _branch(name, kind, children, constraints=(), evidence=()):
    children = tuple(children)
    return PhysicalMacro(name, kind, frozenset().union(*(child.leaves for child in children)),
                         children, tuple(constraints), tuple(evidence))


def build_macro_tree(graph, recognition, *, depth=1, strong_only=False, ungrouped=False):
    if any(node["kind"] == DECODER_PIN for node in graph.nodes):
        raise ValueError("Multi-output decoder pads require their existing physical owner")
    leaves = {node["id"]: PhysicalMacro(f"component:{node['id']}", "primitive",
                                       frozenset({node["id"]})) for node in graph.nodes}
    if ungrouped:
        return _branch("circuit", "root", leaves.values())
    eligible = set(leaves) - {node["id"] for node in graph.nodes if node["kind"].startswith("cc_")}
    claimed = set()
    macros = []

    def add(name, kind, members, constraints=(), evidence=()):
        members = tuple(sorted(set(members) & eligible))
        if len(members) >= 2 and not claimed.intersection(members):
            macros.append(_branch(name, kind, (leaves[node] for node in members),
                                  constraints, evidence))
            claimed.update(members)

    def structures(item):
        if item.kind in {"register_bank", "carry_chain", "repeat", "mux_tree"} and not strong_only:
            add(item.id, item.kind, item.nodes, item.constraints, ("recognized_structure",))
        for child in item.children:
            structures(child)

    structures(recognition.root)
    plan = build_affinity_plan(graph, recognition, AffinityLevel.E, claimed)
    selected_groups = sorted(plan.groups, key=lambda group: (
        "lowering_provenance_affinity" not in group.sources, group.mode != "strong", group.id,
    )) if strong_only else plan.groups
    for group in selected_groups:
        if strong_only and not (
            group.mode == "strong" and "lowering_provenance_affinity" in group.sources
        ):
            continue
        if group.mode != "shared_auxiliary":
            add(group.id, group.mode, group.members, group.hard_constraints, group.sources)
    if not strong_only:
        for item in recognition.structures:
            if item.kind in {"chain", "fanout", "fork_join"}:
                add(item.id, item.kind, item.nodes, item.constraints, ("recognized_structure",))
    items = macros + [leaf for node, leaf in leaves.items() if node not in claimed]
    if depth > 1:
        items = _compose_hierarchy(items, graph, max_depth=depth)
        items = _compose_related(items, plan.nets, eligible)
    return _branch("circuit", "root", items)


def _compose_hierarchy(items, graph, *, max_depth=3, minimum_items=2):
    """Bottom-up module scopes, retaining every selected structural child."""
    records = [(
        item,
        {node: graph.instance_paths.get(node) for node in item.leaves},
    ) for item in items]
    deepest = min(max_depth, max(
        (len(path) for _, paths in records for path in paths.values() if path),
        default=0,
    ))
    for depth in range(deepest, 0, -1):
        groups = defaultdict(list)
        for index, (_, paths) in enumerate(records):
            if not paths or any(path is None or len(path) < depth for path in paths.values()):
                continue
            prefixes = {path[:depth] for path in paths.values()}
            if len(prefixes) == 1:
                groups[next(iter(prefixes))].append(index)
        replacements = {}
        for scope, indices in sorted(groups.items()):
            if len(indices) < minimum_items:
                continue
            children = [records[index][0] for index in indices]
            paths = {
                node: path for index in indices
                for node, path in records[index][1].items()
            }
            replacements[tuple(indices)] = (
                _branch(
                    "hierarchy:" + "/".join(scope), "hierarchy_region", children,
                    evidence=("module_boundary", f"depth:{depth}"),
                ),
                paths,
            )
        if not replacements:
            continue
        consumed = {index for indices in replacements for index in indices}
        records = [
            record for index, record in enumerate(records) if index not in consumed
        ] + list(replacements.values())
    return [item for item, _ in records]


def _compose_related(items, nets, eligible):
    owner = {node: i for i, item in enumerate(items) for node in item.leaves}
    links = {}
    shared = {}
    for net in nets.values():
        if net.high_fanout or net.feedback or net.role in {"CLOCK", "RESET", "ENABLE"}:
            continue
        source = owner[net.driver.node]
        targets = {owner[sink.node] for sink in net.sinks} - {source}
        for target in targets:
            pair = tuple(sorted((source, target)))
            links[pair] = links.get(pair, 0) + 2 / len(net.sinks)
        for left in sorted(targets):
            for right in sorted(targets):
                if left < right:
                    pair = (left, right)
                    shared[pair] = shared.get(pair, 0) + 1 / len(net.sinks)
    for pair, strength in shared.items():
        links[pair] = links.get(pair, 0) + strength
    used = set()
    composed = []
    for (left, right), score in sorted(links.items(), key=lambda item: (-item[1], item[0])):
        a, b = items[left], items[right]
        if (score <= 0 or {left, right} & used or not (a.children or b.children)
                or not (a.leaves | b.leaves) <= eligible or len(a.leaves | b.leaves) > 24):
            continue
        used.update((left, right))
        composed.append(_branch(f"region:{a.id}:{b.id}", "connected_region", (a, b),
                                evidence=("boundary_hypergraph",)))
    return composed + [item for i, item in enumerate(items) if i not in used]


def snapshot_variant(graph, macro, positions, rotations, wires, *, nets=None, spacing=()):
    """Build an origin-relative variant with route ownership at endpoint LCA."""
    nets = analyze_nets(graph) if nets is None else nets
    by_net = {}
    for wire in wires:
        by_net.setdefault(wire["net_id"], []).append(tuple(wire["points"]))
    full = capture_geometry(graph, positions, rotations, wires, nets)
    adjacency = defaultdict(lambda: defaultdict(set))
    for net, start, end in wire_edges(wires):
        adjacency[net][start].add(end)
        adjacency[net][end].add(start)
    terminals = defaultdict(set)
    for pin in full.pin_access:
        terminals[pin.net_id].add(pin.point)
    complete = set()
    for net, points in terminals.items():
        links = adjacency[net]
        pending = [min(points)]
        visited = set(pending)
        while pending:
            point = pending.pop()
            for neighbor in links[point] - visited:
                visited.add(neighbor)
                pending.append(neighbor)
        if len(points) == 1 or points <= visited:
            complete.add(net)

    def collect(node):
        origin = min(positions[leaf] for leaf in node.leaves)
        frame = Transform((-origin[0], -origin[1]))
        child_variants = tuple(
            (variant, Transform(frame.point(point))) for variant, point in map(collect, node.children)
        )
        internal, boundary = net_partition(node, nets)
        inner_children = set().union(*(net_partition(child, nets)[0] for child in node.children))
        routes = tuple((net, tuple(frame.point(point) for point in line))
                       for net in sorted(internal - inner_children) for line in by_net.get(net, ()))
        placements = () if node.children else tuple(
            (leaf, frame.point(positions[leaf]), rotations.get(leaf, 0)) for leaf in sorted(node.leaves)
        )
        ports = []
        for net_id in sorted(boundary):
            net = nets[net_id]
            pins = [pin for pin in full.pin_access if pin.net_id == net_id and pin.node in node.leaves]
            ports.append(MacroBoundaryPort(
                net_id, net.role, net.width, tuple((pin.node, pin.index) for pin in pins),
                tuple((frame.point(pin.point), frame.point(pin.preferred),
                       tuple(frame.point(point) for point in pin.committed)) for pin in pins),
                net.bits,
            ))
        missing = tuple(sorted(internal - complete))
        state = "fully_routed" if not missing else "partially_routed_with_contract" if routes else "unrouted"
        local_spacing = tuple(item for item in spacing
                              if item.get("owners") and set(item["owners"]) <= node.leaves)
        return PhysicalMacroVariant(node.id, node, placements, child_variants, routes, tuple(ports),
                                    state, missing, local_spacing), origin

    variant, origin = collect(macro)
    return variant, Transform(origin)
