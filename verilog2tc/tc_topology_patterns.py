"""Topology pattern semantics built on existing structure/network analysis."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib


@dataclass(frozen=True)
class TopologyPattern:
    id: str
    kind: str
    nodes: tuple[int, ...]
    internal_nets: tuple[int, ...] = ()
    boundary_nets: tuple[int, ...] = ()
    boundary_ports: tuple[tuple[int, str, int, int], ...] = ()
    relations: tuple[str, ...] = ()
    hard_constraints: tuple[str, ...] = ()
    preferences: tuple[str, ...] = ()
    anchor_nodes: tuple[int, ...] = ()
    candidate_rules: tuple[str, ...] = ()
    ownership_priority: int = 0
    confidence: float = 1.0
    source: str = ""
    hints: dict = field(default_factory=dict, compare=False)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "nodes": list(self.nodes),
            "internal_nets": list(self.internal_nets),
            "boundary_nets": list(self.boundary_nets),
            "boundary_ports": [list(port) for port in self.boundary_ports],
            "relations": list(self.relations),
            "hard_constraints": list(self.hard_constraints),
            "preferences": list(self.preferences),
            "anchor_nodes": list(self.anchor_nodes),
            "candidate_rules": list(self.candidate_rules),
            "ownership_priority": self.ownership_priority,
            "confidence": self.confidence,
            "source": self.source,
            "hints": self.hints,
        }


_KIND_SPECS = {
    "chain": (
        "chain", 60,
        ("pin_alignment", "keep_adjacent", "forward_sequence"),
        ("horizontal_chain", "vertical_chain", "folded_chain", "reverse_growth"),
    ),
    "fanout": (
        "fork", 70,
        ("compact_branch_tree", "balanced_consumer_grid"),
        ("one_side_tree", "two_side_tree", "consumer_grid", "short_spine"),
    ),
    "fork_join": (
        "fork_join", 90,
        ("parallel_branches", "shared_entry_exit"),
        ("parallel_rows", "parallel_columns", "asymmetric_join"),
    ),
    "mux_tree": (
        "join", 85,
        ("pin_alignment", "level_depth", "root_convergence"),
        ("symmetric_tree", "level_balanced_tree", "reverse_join_tree"),
    ),
    "feedback": (
        "loop", 95,
        ("state_anchor", "feedback_outside_core"),
        ("state_centered_loop", "outside_feedback_return"),
    ),
    "repeat": (
        "repeat", 100,
        ("equal_instance_geometry",),
        ("representative_copy", "alternate_orientation"),
    ),
    "carry_chain": (
        "repeat", 100,
        ("equal_slice_geometry", "carry_order"),
        ("carry_row", "carry_column", "representative_copy"),
    ),
    "register_bank": (
        "repeat", 100,
        ("uniform_pitch", "preserve_order"),
        ("register_row", "register_column", "representative_copy"),
    ),
    "attach": (
        "attach", 50,
        ("service_target_adjacent",),
        ("adjacent_left", "adjacent_right", "adjacent_above", "adjacent_below"),
    ),
}


def _digest(value):
    return hashlib.blake2b(repr(value).encode(), digest_size=8).hexdigest()


def _from_structure(item):
    if item.kind not in _KIND_SPECS:
        return None
    kind, priority, preferences, rules = _KIND_SPECS[item.kind]
    relations = [item.kind]
    if item.kind == "fanout":
        relations.append(f"consumers:{max(0, len(item.nodes)-1)}")
    if item.kind == "mux_tree":
        relations.extend((
            "mux_tree",
            f"levels:{len(item.hints.get('levels', ()))}",
        ))
    anchors = ()
    if item.kind == "mux_tree":
        anchors = tuple(dict.fromkeys((
            item.hints.get("root"),
            *(item.hints.get("levels") or ()),
            *item.nodes,
        )))
        anchors = tuple(node for node in anchors if isinstance(node, int))
    elif item.kind == "attach":
        anchors = (item.hints["anchor"],)
    elif item.kind == "feedback":
        anchors = (item.hints.get("state"),)
        anchors = tuple(node for node in anchors if isinstance(node, int))
    elif item.kind == "fork_join":
        anchors = tuple(
            node for node in (item.hints.get("entry"), item.hints.get("root"))
            if isinstance(node, int)
        )
    elif item.nodes:
        anchors = (item.nodes[0],)
    return TopologyPattern(
        id=f"pattern-{kind}-{_digest((item.kind, item.nodes))}",
        kind=kind,
        nodes=tuple(item.nodes),
        internal_nets=tuple(item.internal_nets),
        boundary_nets=tuple(item.external_nets),
        boundary_ports=tuple(item.boundary_ports),
        relations=tuple(relations),
        hard_constraints=item.mandatory_constraints,
        preferences=() if kind == "repeat" else preferences,
        anchor_nodes=anchors,
        candidate_rules=rules,
        ownership_priority=priority,
        confidence=item.confidence,
        source=f"recognition:{item.kind}",
        hints=dict(item.hints),
    )


def extract_topology_patterns(graph, recognition, topology):
    """Extract pattern semantics without re-running structural recognition."""
    patterns = []
    covered_kinds = set()
    for item in recognition.structures:
        pattern = _from_structure(item)
        if pattern is None:
            continue
        patterns.append(pattern)
        covered_kinds.add(item.kind)

    # Preserve direct joins even when they are not a compiler MUX lowering.
    existing_join_nodes = {
        node for pattern in patterns
        if pattern.kind == "join" for node in pattern.anchor_nodes
    }
    for node in graph.nodes:
        node_id = node["id"]
        if recognition.roles.get(node_id) == "width_adapter":
            continue
        if len(node["inputs"]) < 2 or node_id in existing_join_nodes:
            continue
        nodes = tuple(dict.fromkeys((*node["inputs"], node_id)))
        patterns.append(TopologyPattern(
            id=f"pattern-join-{_digest(nodes)}",
            kind="join",
            nodes=nodes,
            relations=(f"inputs:{len(node['inputs'])}",),
            hard_constraints=("input_mapping",),
            preferences=("pin_alignment", "reverse_growth"),
            anchor_nodes=(node_id,),
            candidate_rules=("symmetric_join", "reverse_join", "asymmetric_join"),
            ownership_priority=75,
            confidence=.75,
            source="network:multi_input",
        ))

    existing_forks = {p.nodes[0] for p in patterns if p.kind == "fork"}
    for net in topology.profiles.values():
        if net.net_id not in existing_forks:
            if net.fanout < 2:
                continue
            sinks = tuple(dict.fromkeys(pin.node for pin in net.net.sinks))
            if len(sinks) < 2:
                continue
            nodes = tuple(dict.fromkeys((net.net_id, *sinks)))
            patterns.append(TopologyPattern(
                id=f"pattern-fork-{_digest(nodes)}",
                kind="fork",
                nodes=nodes,
                boundary_nets=(net.net_id,),
                relations=(f"consumers:{net.fanout}", "shared_driver"),
                hard_constraints=("shared_driver",),
                preferences=("compact_branch_tree", "balanced_consumer_grid"),
                anchor_nodes=(net.net_id,),
                candidate_rules=(
                    "one_side_tree", "two_side_tree", "consumer_grid", "short_spine",
                ),
                ownership_priority=70,
                confidence=.8,
                source="network:fanout",
            ))

    for group in topology.groups:
        if len(group) < 2:
            continue
        patterns.append(TopologyPattern(
            id=f"pattern-bundle-{_digest(group)}",
            kind="bundle",
            nodes=tuple(group),
            boundary_nets=tuple(group),
            relations=(f"parallel_nets:{len(group)}",),
            hard_constraints=("preserve_parallel_order",),
            preferences=("ordered_lanes", "shared_consumer_rows"),
            anchor_nodes=tuple(group),
            candidate_rules=("parallel_lanes", "ordered_bundle_grid"),
            ownership_priority=30,
            confidence=.9,
            source="network:shared_group",
        ))

    for net_id in sorted(topology.skeletons):
        patterns.append(TopologyPattern(
            id=f"pattern-spine-{net_id}",
            kind="spine",
            nodes=(net_id,),
            boundary_nets=(net_id,),
            relations=("shared_network",),
            hard_constraints=("consumer_access",),
            preferences=("short_local_spine",),
            anchor_nodes=(net_id,),
            candidate_rules=("local_branch_tree", "short_spine", "architectural_backbone"),
            ownership_priority=40,
            confidence=topology.profiles[net_id].rank,
            source="network:skeleton",
        ))
    return tuple(patterns)


def resolve_pattern_ownership(patterns, graph=None):
    """Assign each movable component to one deterministic primary pattern."""
    ordered = sorted(
        patterns,
        key=lambda pattern: (
            -pattern.ownership_priority,
            -pattern.confidence,
            len(pattern.nodes),
            pattern.id,
        ),
    )
    owners = {}
    for pattern in ordered:
        for node in pattern.nodes:
            owners.setdefault(node, pattern.id)
    if graph is not None:
        for node in graph.nodes:
            owners.setdefault(node["id"], "flexible")
    return owners


def resolve_network_ownership(patterns):
    """Internal network ownership may be shared at pattern boundaries."""
    owners = {}
    for pattern in sorted(
        patterns,
        key=lambda item: (-item.ownership_priority, item.id),
    ):
        for net_id in pattern.internal_nets:
            owners.setdefault(net_id, pattern.id)
    return owners
