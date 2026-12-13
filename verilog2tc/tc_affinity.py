"""Physical-net evidence for bounded local placement groups."""

from collections import defaultdict
from dataclasses import dataclass, replace
from enum import IntEnum
from itertools import combinations

from .tc_primitives import SEQ_KINDS
from .tc_topology import Pin, analyze_nets, instance_path


class AffinityLevel(IntEnum):
    A = 0
    B = 1
    C = 2
    D = 3
    E = 4


@dataclass(frozen=True)
class Dependency:
    net: int
    driver: Pin
    sinks: tuple[Pin, ...]
    mode: str
    sources: tuple[str, ...]
    strength: float


@dataclass(frozen=True)
class LocalFunctionalGroup:
    id: str
    mode: str
    members: tuple[int, ...]
    movable: tuple[int, ...]
    labels: tuple[str, ...]
    sources: tuple[str, ...]
    internal_nets: tuple[int, ...] = ()
    boundary_nets: tuple[int, ...] = ()
    boundary_ports: tuple[tuple[int, int], ...] = ()
    hard_constraints: tuple[str, ...] = ()
    pattern_ids: tuple[str, ...] = ()


@dataclass
class AffinityPlan:
    level: AffinityLevel
    nets: dict
    dependencies: tuple[Dependency, ...]
    hyperedges: tuple[dict, ...]
    groups: tuple[LocalFunctionalGroup, ...]
    ownership: dict[int, str]
    conflicts: tuple[dict, ...]


_AUXILIARY = {
    "constant", "on", "off", "not_bit", "not_word",
}
_PORTS = {"cc_input", "cc_output", "decoder_pin"}
_CATEGORIES = {
    "Arithmetic": {"add", "neg", "inc", "mul", "div", "mod", "full_adder"},
    "Comparison": {"equal", "less_s", "less_u"},
    "Control": {"decoder_1", "decoder_2", "decoder_3"},
}


def _category(kind):
    if kind in SEQ_KINDS:
        return "Register"
    if kind.startswith(("mux_", "switch_")):
        return "Selection"
    if kind.startswith(("and", "or", "xor", "nand", "nor", "xnor", "not")):
        return "Bitwise"
    if kind.startswith(("shl", "shr", "sar", "ror", "rol", "shift")):
        return "Shift"
    return next((label for label, kinds in _CATEGORIES.items() if kind in kinds), None)


def build_affinity_plan(graph, recognition, level, rigid_nodes=()):
    level = AffinityLevel(level)
    nets = analyze_nets(graph)
    kinds = {node["id"]: node["kind"] for node in graph.nodes}
    scopes = {node: instance_path(graph, node) for node in kinds}
    movable = set(kinds) - set(rigid_nodes)
    movable = {node for node in movable if kinds[node] not in _PORTS}
    ownership = {node: "hard_structure" for node in rigid_nodes}
    lowering = defaultdict(set)
    for key, operation in graph.lowering_operations.items():
        for node in operation.components:
            origin = graph.provenance.get(node, {})
            if origin.get("cell") == operation.cell and node in scopes:
                lowering[node].add((scopes[node], key))

    banks = {node: item.id for item in recognition.structures if item.kind == "register_bank"
             for node in item.nodes}
    assembled = {item.nodes[0]: item.hints["anchor"] for item in recognition.structures
                 if item.kind == "attach" and item.hints.get("output_adapter")}
    bank_attachments = defaultdict(list)
    incident = defaultdict(set)
    operands = defaultdict(set)
    downstream = defaultdict(set)
    dependencies = []
    hyperedges = []
    requested = []
    for net in nets.values():
        driver = net.driver.node
        consumers = {pin.node for pin in net.sinks}
        for node in consumers | {driver}:
            incident[node].add(net.id)
        suppressed = net.high_fanout or net.role in {"CLOCK", "RESET"} or (
            net.role in {"CONTROL", "ENABLE", "FEEDBACK"} and len(consumers) > 3
        )
        if len(net.sinks) > 1:
            hyperedges.append({
                "net": net.id, "driver": driver,
                "sinks": [(pin.node, pin.index) for pin in net.sinks],
                "role": net.role, "weight": 0 if suppressed else 1 / len(net.sinks),
            })
        if suppressed or net.feedback:
            continue
        local = tuple(pin for pin in net.sinks if scopes[pin.node] == scopes[driver])
        if len(local) != len(net.sinks):
            # A bank lane may connect to a parent-scope bit extractor. The
            # physical pin and recognized bank supply the scope boundary proof.
            targets = {pin.node for pin in net.sinks}
            if not (len(targets) == 1 and next(iter(targets)) in banks
                    and kinds[driver] == "static_indexer"
                    and all(scopes[pin.node][:len(scopes[driver])] == scopes[driver]
                            for pin in net.sinks)):
                continue
            local = net.sinks
        for sink in local:
            if sink.role == "DATA" and net.role not in {"CONSTANT", "CONTROL", "ENABLE"}:
                operands[sink.node].add(net.id)
                downstream[driver].add(sink.node)
        sources = ["direct_connection_affinity"]
        exclusive = len(consumers) == 1
        if exclusive:
            sources.append("exclusive_consumer_affinity")
        if scopes[driver]:
            sources.append("hierarchy_affinity")
        same_operation = exclusive and bool(lowering[driver] & lowering[local[0].node])
        if same_operation:
            sources.append("lowering_provenance_affinity")
        auxiliary = kinds[driver] in _AUXILIARY or (
            recognition.roles.get(driver) == "width_adapter" and driver not in assembled
        ) or (
            _category(kinds[driver]) in {"Bitwise", "Comparison", "Control"}
            and all(pin.role in {"CONTROL", "ENABLE"} for pin in local)
        )
        if exclusive and assembled.get(local[0].node) == driver:
            mode = "strong"
            sources.append("exclusive_result_assembly")
        elif (exclusive and recognition.roles.get(driver) == "interconnect"
              and recognition.roles.get(local[0].node) == "interconnect"):
            # Neighboring joins in a bus assembly tree retain separate owners.
            mode = "strong"
            sources.append("bus_assembly")
        elif auxiliary:
            mode = "attach" if exclusive else "shared_auxiliary"
        elif exclusive and (
            same_operation or kinds[driver] == "neg" and kinds[local[0].node] == "add"
            or _category(kinds[driver]) == "Comparison" and kinds[local[0].node] in _AUXILIARY
        ):
            mode = "strong"
        else:
            mode = "direct"
        strength = (4 if mode == "attach" else 3 if same_operation else 2 if mode == "strong" else 1)
        dependency = Dependency(net.id, net.driver, local, mode, tuple(sources), strength / len(local))
        dependencies.append(dependency)
        sink = local[0].node
        if ((level >= AffinityLevel.B and mode in {"attach", "shared_auxiliary"})
                or (level >= AffinityLevel.C and mode == "strong")) and kinds[sink] not in _PORTS:
            if mode == "attach" and sink in banks:
                bank_attachments[banks[sink], kinds[driver], local[0].index].append(dependency)
            elif mode != "shared_auxiliary" or len(consumers) <= 3:
                requested.append((
                    0 if mode == "attach" else 1 if mode == "strong" else 3,
                    mode, (driver, *sorted(consumers)), (driver,), tuple(sources),
                ))

    for edges in bank_attachments.values():
        members = tuple(dict.fromkeys(
            node for edge in edges for node in (edge.driver.node, edge.sinks[0].node)
        ))
        requested.append((0, "bank_attach", members, tuple(edge.driver.node for edge in edges),
                          (*edges[0].sources, "uniform_pitch")))

    if level >= AffinityLevel.D:
        peers = defaultdict(set)
        for table in (operands, downstream):
            inverted = defaultdict(list)
            for node, signals in table.items():
                category = _category(kinds[node])
                if node in movable and category:
                    for signal in signals:
                        inverted[scopes[node], category, signal].append(node)
            for nodes in inverted.values():
                if len(nodes) <= 5:
                    for pair in combinations(sorted(nodes), 2):
                        peers[pair].add("shared_operand_affinity" if table is operands else "common_sink_affinity")
        strong_peers = {
            (left, right): evidence for (left, right), evidence in peers.items()
            if len(operands[left] & operands[right]) >= 2
            or evidence == {"shared_operand_affinity", "common_sink_affinity"}
        }
        assigned = set()
        for (left, right), evidence in sorted(strong_peers.items(),
                                               key=lambda item: (-len(item[1]), item[0])):
            if assigned & {left, right}:
                continue
            members = [left, right]
            evidence = set(evidence)
            for peer in sorted(operands):
                if peer in assigned or peer in members or len(members) >= 4:
                    continue
                links = [strong_peers.get(tuple(sorted((peer, member)))) for member in members]
                if all(links):
                    members.append(peer)
                    evidence.update(*links)
            assigned.update(members)
            requested.append((2, "functional", tuple(members), tuple(members),
                              (*sorted(evidence), "functional_similarity")))

    hard = defaultdict(set)
    structure_nodes = defaultdict(list)
    for item in recognition.structures:
        if item.kind in {"register_bank", "repeat", "carry_chain", "mux_tree"}:
            for node in item.nodes:
                hard[node].update(item.mandatory_constraints)
                structure_nodes[node].append(item.id)
    groups = []
    conflicts = []
    for _, mode, members, movers, sources in sorted(requested, key=lambda item: item[0]):
        member_set = set(members)
        owners = set(movers) & ownership.keys()
        if owners:
            conflicts.append({"mode": mode, "members": members, "owners": sorted(owners)})
            continue
        active = tuple(node for node in movers if node in movable and node not in ownership)
        if not active:
            continue
        group_id = f"affinity:{mode}:{members[0]}:{members[-1]}"
        for node in active:
            ownership[node] = group_id
        network = set().union(*(incident[node] for node in members))
        internal = tuple(sorted(net for net in network
                                if nets[net].driver.node in member_set
                                and all(pin.node in member_set for pin in nets[net].sinks)))
        boundary = tuple(sorted(network - set(internal)))
        ports = tuple(sorted({(pin.node, pin.index) for net in boundary
                              for pin in (nets[net].driver, *nets[net].sinks)
                              if pin.node in member_set}))
        constraints = set().union(*(hard[node] for node in members))
        if mode == "bank_attach":
            constraints.add("uniform_pitch")
        constraints = tuple(sorted(constraints))
        if any(structure_nodes[node] for node in members):
            sources = (*sources, "structural_membership")
        if any("equal_slice_geometry" in hard[node] for node in members):
            sources = (*sources, "repeated_slice_affinity")
        labels = tuple(sorted({label for node in members if (label := _category(kinds[node]))}))
        groups.append(LocalFunctionalGroup(
            group_id, mode, members, active, labels, sources, internal, boundary, ports, constraints,
        ))
    return AffinityPlan(level, nets, tuple(dependencies), tuple(hyperedges), tuple(groups), ownership,
                        tuple(conflicts))


def organize_affinity_groups(plan, patterns):
    """Inherit structural branch/lane order while keeping attachment direction."""
    uses = defaultdict(list)
    for pattern in patterns:
        if pattern.kind in {"chain", "fork", "join", "repeat", "fork_join", "spine", "bundle"}:
            for rank, node in enumerate(pattern.nodes):
                if node not in pattern.anchor_nodes or pattern.kind not in {"fork", "spine"}:
                    uses[node].append((pattern, rank))

    def order(group):
        # From convergence towards sources for an electrical chain. A target
        # then stays put when the upstream auxiliary is constructed.
        priority = {"attach": 0, "bank_attach": 0, "strong": 1, "functional": 2,
                    "shared_auxiliary": 3}[group.mode]
        anchors = tuple(set(group.members) - set(group.movable)) or group.members
        references = [(pattern, rank) for node in anchors for pattern, rank in uses[node]]
        rank = min((-pattern.ownership_priority, pattern.id,
                    -slot if pattern.kind == "chain" else slot)
                   for pattern, slot in references) if references else (0, "", 0)
        constraints = set(group.hard_constraints)
        for pattern, _ in references:
            constraints.update(pattern.hard_constraints)
        return (priority, rank), replace(
            group, pattern_ids=tuple(sorted({pattern.id for pattern, _ in references})),
            hard_constraints=tuple(sorted(constraints)),
        )

    groups = tuple(group for _, group in sorted(map(order, plan.groups), key=lambda item: item[0]))
    return replace(plan, groups=groups)
