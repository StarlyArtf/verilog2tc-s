"""Recognize schematic structures in the electrical hypergraph without rewriting it."""

from collections import defaultdict
from dataclasses import dataclass, field
import hashlib
import re

from .tc_ir import TCNetlist
from .tc_region_inference import Region, infer_regions
from .tc_provenance import verified_chunk_members
from .tc_primitives import DECODER_PIN, DECODER_PINS, SEQ_KINDS, STATE_PORTS, latched_input
from .tc_topology import Net, analyze_nets, instance_path

PORTS = {"cc_input", "cc_output"}
CONTROL = {"CLOCK", "RESET", "ENABLE", "CONTROL"}
AUXILIARY = {"constant", "on", "off", "not_bit", "not_word"}
MUXES = {"mux_bit", "mux_word"}


@dataclass
class Structure:
    id: str
    kind: str
    nodes: tuple[int, ...]
    children: list["Structure"] = field(default_factory=list)
    internal_nets: tuple[int, ...] = ()
    external_nets: tuple[int, ...] = ()
    boundary_ports: tuple[tuple[int, str, int, int], ...] = ()
    constraints: tuple[str, ...] = ()
    confidence: float = 1.0
    provenance: str = ""
    hints: dict = field(default_factory=dict)

    @property
    def mandatory_constraints(self):
        # constraints also includes grammar guides such as bus_spine.
        if self.kind == "carry_chain":
            return (("equal_slice_geometry", "carry_order") if self.hints.get("slices")
                    else ("carry_order",))
        if self.kind == "chain" and self.hints.get("local_axes"):
            return ("data_dependency", "local_sequence")
        return {
            "chain": ("data_dependency",),
            "register_bank": ("uniform_pitch", "preserve_order"),
            "repeat": ("equal_instance_geometry",),
        }.get(self.kind, ())

    def leaf_nodes(self):
        if not self.children:
            return self.nodes
        return tuple(n for child in self.children for n in child.leaf_nodes())


@dataclass
class Recognition:
    root: Structure
    structures: list[Structure]
    nets: dict[int, Net]
    datapath: tuple[int, ...]
    control: tuple[int, ...]
    feedback: tuple[int, ...]
    fallback: list[dict]
    logical_buses: dict = field(default_factory=dict)
    roles: dict[int, str] = field(default_factory=dict)
    regions: tuple[Region, ...] = ()


def component_roles(graph, nets):
    """Classify supported TC-IR primitives by opcode and actual port widths.

    TC-IR represents splitter outputs as static slices. Decoder pins are
    logical wire identities. Neither is a separate compute operation.
    """
    roles = {}
    for node in graph.topo_order():
        part = graph.nodes[node]
        kind = part["kind"]
        inputs = part["inputs"]
        if kind in PORTS:
            role = "io"
        elif kind in STATE_PORTS:
            role = "storage"
        elif kind in {"on", "off", "constant"}:
            role = "constant"
        elif kind in MUXES or kind in DECODER_PINS or kind in {"switch_bit", "switch_word"}:
            role = "select"
        elif kind == DECODER_PIN:
            role = "interconnect"
        elif kind == "static_indexer":
            role = "width_adapter" if part["out_bits"] < nets[inputs[0]].width else "interconnect"
        elif kind == "concatenator_2":
            data = {src for src in inputs if roles[src] != "constant"}
            role = "width_adapter" if (
                len(data) == 1 and part["out_bits"] > nets[next(iter(data))].width
            ) else "interconnect"
        else:
            role = "compute"
        roles[node] = role
    return roles


def _digest(data):
    return hashlib.blake2b(repr(data).encode(), digest_size=10).hexdigest()


def _fingerprints(graph, parents, successors):
    initial = [
        (n["kind"], n["bits"], n["out_bits"], len(n["inputs"]),
         tuple(n["settings"]) if n["kind"] == "static_indexer" else ())
        for n in graph.nodes
    ]
    current = [_digest(item) for item in initial]
    for _ in range(2):
        current = [
            _digest((current[i], tuple(current[p] for p in parents[i]),
                     tuple(sorted(current[s] for s in successors[i]))))
            for i in range(len(initial))
        ]
    return current


def _adder_slices(graph, successors):
    nodes = graph.nodes
    for gate in nodes:
        if gate["kind"] != "or_bit":
            continue
        a, b = gate["inputs"]
        if nodes[a]["kind"] != "and_bit" or nodes[b]["kind"] != "and_bit":
            continue
        for generate, combine in ((a, b), (b, a)):
            for prop, carry in (nodes[combine]["inputs"], nodes[combine]["inputs"][::-1]):
                if nodes[prop]["kind"] != "xor_bit":
                    continue
                if sorted(nodes[prop]["inputs"]) != sorted(nodes[generate]["inputs"]):
                    continue
                sums = [i for i in successors[prop] if nodes[i]["kind"] == "xor_bit"
                        and sorted(nodes[i]["inputs"]) == sorted((prop, carry))]
                if len(sums) != 1:
                    continue
                members = (prop, generate, sums[0], combine, gate["id"])
                if len(set(members)) == 5:
                    yield carry, gate["id"], members
                break
            else:
                continue
            break


def _dominator_sets(nodes, order, parents, successors):
    """Bitset dominance on the data DAG, with virtual entry/exit represented by zero."""
    dominators = [0] * len(nodes)
    postdominators = [0] * len(nodes)
    for traversal, links, result in ((order, parents, dominators), (reversed(order), successors, postdominators)):
        for node in traversal:
            adjacent = links[node]
            common = result[adjacent[0]] if adjacent else 0
            for other in adjacent[1:]:
                common &= result[other]
            result[node] = common | (1 << node)
    return dominators, postdominators


def _verified_repeats(graph, key):
    """One-to-one port-labelled matching of generated/instantiated regions.

    WL labels narrow the match. Ambiguous automorphisms are left to the ordinary
    region layout rather than guessing an internal correspondence.
    """
    groups = defaultdict(list)
    for n in graph.nodes:
        node = n["id"]
        path = instance_path(graph, node)
        if path and n["kind"] not in PORTS:
            groups[path].append(node)
    templates = defaultdict(list)
    for path, members in sorted(groups.items()):
        region = set(members)

        def external(source):
            n = graph.nodes[source]
            return n["kind"], n["out_bits"]

        base = {n: (graph.nodes[n]["kind"], graph.out_width(n), len(graph.nodes[n]["inputs"])) for n in members}
        wl = {n: _digest(key) for n, key in base.items()}
        children = defaultdict(list)
        for n in members:
            for port, source in enumerate(graph.nodes[n]["inputs"]):
                if source in region:
                    children[source].append((port, n))
        for _ in range(2):
            wl = {
                n: _digest((wl[n], tuple(wl[s] if s in region else external(s) for s in graph.nodes[n]["inputs"]),
                            tuple(sorted((p, wl[dst]) for p, dst in children[n]))))
                for n in members
            }
        if len(set(wl.values())) != len(members):
            continue
        ordered = tuple(sorted(members, key=lambda n: (wl[n], key(n))))
        slot = {n: i for i, n in enumerate(ordered)}
        exact = tuple((base[n], tuple(("inside", slot[s]) if s in slot else ("boundary", external(s))
                                     for s in graph.nodes[n]["inputs"])) for n in ordered)
        family = tuple(re.sub(r"\[\d+\]$", "[]", p) for p in path[:-1])
        templates[family, exact].append((path, ordered))
    return [items for items in templates.values() if len(items) > 1]


def recognize(graph: TCNetlist, nets: dict[int, Net] | None = None, *, use_provenance=True) -> Recognition:
    nets = analyze_nets(graph) if nets is None else nets
    nodes = graph.nodes
    roles = component_roles(graph, nets)
    order = graph.topo_order()
    parents = {i: [] for i in order}
    successors = {i: [] for i in order}
    sinks_by_node = defaultdict(list)
    for net in nets.values():
        for pin in net.sinks:
            sinks_by_node[net.id].append(pin.node)
            if (net.role not in CONTROL | {"CONSTANT", "FEEDBACK"} and pin.role not in CONTROL
                    and not latched_input(nodes[pin.node], pin.index)):
                parents[pin.node].append(net.id)
                successors[net.id].append(pin.node)
    ranks = [0] * len(nodes)
    for node in order:
        if parents[node]:
            ranks[node] = 1 + max(ranks[p] for p in parents[node])
    fingerprints = _fingerprints(graph, parents, successors)

    def key(node):
        return ranks[node], instance_path(graph, node), nodes[node]["label"], fingerprints[node], node

    def new(kind, members, confidence, why, **hints):
        members = tuple(dict.fromkeys(members))
        ids = set(members)
        internal, external, boundary = [], [], []
        relevant = ids | {s for n in members for s in nodes[n]["inputs"]}
        for net_id in sorted(relevant & nets.keys()):
            net = nets[net_id]
            inside = [pin for pin in net.sinks if pin.node in ids]
            if net_id in ids and len(inside) == len(net.sinks):
                internal.append(net_id)
            elif net_id in ids or inside:
                external.append(net_id)
                if net_id in ids:
                    boundary.append((net_id, "out", net_id, -1))
                else:
                    boundary.extend((net_id, "in", pin.node, pin.index) for pin in inside)
        operators = {
            "carry_chain": ("preserve_bit_order", "repeat", "align_carry"),
            "chain": ("data_dependency",),
            "register_bank": ("equal_pitch", "bus_spine", "preserve_order"),
            "feedback": ("return_outside", "keep_adjacent"),
            "mux_tree": ("tree", "align_branches"),
            "fork_join": ("parallel", "align_join"),
            "control_datapath": ("control_lane", "datapath_spine"),
        }
        return Structure(
            f"{kind}-{_digest(members)}", kind, members, internal_nets=tuple(internal),
            external_nets=tuple(external), boundary_ports=tuple(boundary),
            constraints=operators.get(kind, (kind,)), confidence=confidence, provenance=why, hints=hints,
        )

    candidates = []
    logical_buses = {}
    for lowering in graph.mux_lowerings.values() if use_provenance else ():
        verified = lowering.region(graph)
        if verified is None:
            continue
        root, branches, levels = verified
        selectors = tuple((index, node) for index, node in lowering.selector_members() if node in nets)
        if len(selectors) > 1:
            logical_buses[f"{lowering.cell}:selector"] = selectors
        candidates.append(new(
            "mux_tree", branches, 1.1, "verified lowering pin connections",
            root=root, branches=branches, levels=levels,
            source="compiler_provenance", cell=lowering.cell,
        ))
    if use_provenance:
        for group in graph.chunk_lowerings.values():
            groups = verified_chunk_members(graph, group)
            if len(groups) < 2:
                continue
            members = tuple(node for chunk in groups for node in chunk)
            candidates.append(new(
                group.kind, members, 1.09, "verified ordered lowering chunks",
                source="compiler_provenance", cell=group.cell, compiler_chunks=groups,
            ))
        labels = {n["label"]: n for n in nodes if n["kind"] in PORTS}
        for bundle in graph.port_bundles.values():
            if len(bundle.chunks) < 2:
                continue
            entries = []
            for label, offset, width in bundle.chunks:
                port = labels.get(label)
                if port is None:
                    continue
                net_id = port["id"] if bundle.direction == "input" else port["inputs"][0]
                if net_id in nets and nets[net_id].width == width:
                    entries.append((offset, net_id))
            if len(entries) > 1 and len({net for _, net in entries}) == len(entries):
                logical_buses[f"port:{bundle.name}"] = tuple(entries)
    adders = list(_adder_slices(graph, successors))
    slices = {}
    for cin, cout, members in adders:
        item = new("bit_slice", members, 1.0, "full-adder port topology", carry_in=cin, carry_out=cout)
        slices[cout] = item
        candidates.append(item)
    used_carry = {cin for cin, _, _ in adders}
    for end in sorted(slices.keys() - used_carry, key=key):
        chain = []
        here = end
        while here in slices:
            item = slices[here]
            chain.append(item)
            here = item.hints["carry_in"]
        if len(chain) > 1:
            chain.reverse()
            candidates.append(new("carry_chain", (n for s in chain for n in s.nodes), 1.0,
                                  "matched full-adder carry out to next carry in",
                                  slices=[s.nodes for s in chain]))

    internal = {n["id"] for n in nodes if n["kind"] not in PORTS}
    bank = defaultdict(list)
    for n in nodes:
        if n["kind"] in SEQ_KINDS - {"counter"}:
            path = instance_path(graph, n["id"])
            if not path:
                continue
            family = tuple(re.sub(r"\[\d+\]", "[]", p) for p in path)
            # Storage slices in one bank have different data and may have
            # individually gated writes. Their identity comes from the retained
            # RTL instance family, storage primitive and width.
            bank[n["kind"], n["bits"], family].append(n["id"])
    for group in bank.values():
        if len(group) >= 2:
            def number(n):
                indices = re.findall(r"\[(\d+)\]", ".".join(instance_path(graph, n)))
                return (int(indices[-1]) if indices else n), key(n)
            candidates.append(new("register_bank", sorted(group, key=number), .98,
                                  "same native write data, storage kind and width"))

    for n in nodes:
        node = n["id"]
        if n["kind"] not in MUXES:
            continue
        if any(nodes[p]["kind"] in MUXES and node in nodes[p]["inputs"][1:]
               for p in sinks_by_node[node]) and len(set(sinks_by_node[node])) == 1:
            continue
        tree = {node: []}
        stack = [node]
        while stack:
            parent = stack.pop()
            for source in nodes[parent]["inputs"][1:]:
                if nodes[source]["kind"] in MUXES and sinks_by_node[source] == [parent] and source not in tree:
                    tree[parent].append(source)
                    tree[source] = []
                    stack.append(source)
        if len(tree) >= 2:
            candidates.append(new("mux_tree", tree, .98, "MUX data pins; exclusive branches",
                                  root=node, branches=tree))

    for state in order:
        n = nodes[state]
        if n["kind"] not in STATE_PORTS:
            continue
        origin = n["inputs"][STATE_PORTS[n["kind"]].write_data]
        if nets.get(origin) and nets[origin].feedback:
            # Intersect the Q cone with the backward D cone, excluding other state.
            reaches = {state}
            for node in order:
                if any(source in reaches for source in parents[node]):
                    reaches.add(node)
            # The feedback net itself is intentionally omitted from the DAG
            # successor relation at the state input.
            back, todo = set(), [origin]
            while todo:
                node = todo.pop()
                if node in back or node not in reaches:
                    continue
                back.add(node)
                todo.extend(parents[node])
            if state in back and len(back) <= 32:
                update = [i for i in order if i in back and i != state]
                candidates.append(new("feedback", [state, *update], .97, "Q-to-D data dependency", state=state))
        elif n["kind"] == "counter":
            candidates.append(new("feedback", (state,), .95, "TC native counter has internal state update", state=state))

    for node in sorted(internal, key=key):
        if len(successors[node]) < 2:
            continue
        group = set(successors[node]) & internal
        if 2 <= len(group) <= 16 and all(len(parents[i]) == 1 for i in group):
            candidates.append(new("fanout", [node, *sorted(group, key=key)], .91,
                                  "exclusive data fan-out", root=node))

    dom, post = _dominator_sets(nodes, order, parents, successors)
    for sink in sorted(internal, key=key):
        branches = parents[sink]
        if len(branches) < 2 or len(set(branches)) != len(branches):
            continue
        common = dom[branches[0]]
        for branch in branches[1:]:
            common &= dom[branch]
        common_nodes = []
        while common:
            low = common & -common
            common_nodes.append(low.bit_length()-1)
            common ^= low
        if common_nodes:
            source = max(common_nodes, key=key)
            if source in internal and post[source] & (1 << sink):
                middle, todo = set(), [i for i in branches if i != source]
                while todo and len(middle) < 25:
                    node = todo.pop()
                    if node not in middle and node != source:
                        middle.add(node)
                        todo.extend(parents[node])
                if 2 <= len(middle) < 25 and middle <= internal:
                    candidates.append(new("fork_join", [source, *sorted(middle, key=key), sink], .90,
                                          "data dominator and postdominator", root=sink, entry=source))
        group = [p for p in branches if p in internal and len(select := successors[p]) == 1
                 and select[0] == sink and nodes[p]["kind"] not in SEQ_KINDS]
        if len(group) >= 2 and all(not (set(parents[p]) & set(group)) for p in group):
            kind = "tree" if any(parents[p] for p in group) else "fanin"
            candidates.append(new(kind, [*group, sink], .78, "ordered exclusive inputs", root=sink, branches=group))

    # Follow real direct data edges only. Adapter ownership is orthogonal
    # to this traversal, so chain generation always has a real pin pair.
    stages = {i for i in internal if roles[i] in {"compute", "select"}}
    for start in sorted(stages, key=key):
        pred = parents[start]
        if len(pred) == 1 and pred[0] in stages and len(successors[pred[0]]) == 1:
            continue
        chain = [start]
        while len(successors[chain[-1]]) == 1:
            nxt = successors[chain[-1]][0]
            if nxt not in stages or len(parents[nxt]) != 1:
                break
            chain.append(nxt)
        if len(chain) >= 2:
            candidates.append(new("chain", chain, .89, "unbranched functional stages with direct data pins"))

    for repeats in _verified_repeats(graph, key):
        items = [new("functional_region", row, .97, "RTL instance and exact port-labelled match", instance=path)
                 for path, row in repeats]
        candidates.extend(items)
        candidates.append(new("repeat", (i for s in items for i in s.nodes), .97,
                              "WL candidates with exact port-labelled correspondence",
                              instances=[s.nodes for s in items]))

    for n in nodes:
        node = n["id"]
        if roles[node] == "width_adapter":
            sinks = set(sinks_by_node[node])
            if len(sinks) != 1:
                continue
            sources = {i for i in n["inputs"] if roles[i] != "constant"}
            if len(sources) != 1:
                continue
            source = next(iter(sources))
            consumer = next(iter(sinks))
            if source in stages and set(sinks_by_node[source]) == {node}:
                candidates.append(new(
                    "attach", (node, source), .92,
                    "exclusive result assembly with one variable source",
                    anchor=source, output_adapter=True, consumer=consumer,
                ))
            elif consumer in stages or roles[consumer] == "storage":
                candidates.append(new(
                    "attach", (node, consumer), .74,
                    "single consumer input adaptation", anchor=consumer,
                ))
            continue
        if n["kind"] not in AUXILIARY:
            continue
        owners = set(sinks_by_node[node]) & internal
        if len(owners) == 1 and len(set(sinks_by_node[node])) == 1:
            owner = next(iter(owners))
            candidates.append(new("attach", (node, owner), .74, "one consumer", anchor=owner))

    named_groups = defaultdict(list)
    for node in internal:
        hints = graph.net_hints.get(node, {}) | graph.provenance.get(node, {}).get("hints", {})
        path = instance_path(graph, node)
        group = hints.get("tc_group") or (path[0] if path else "")
        if group:
            named_groups[group].append(node)
    for name, group in sorted(named_groups.items()):
        if len(group) >= 2:
            candidates.append(new("functional_region", sorted(group, key=key), .88,
                                  "retained HDL instance or tc_group hint", label=name))

    # A long path through the data DAG is scored by word width, operation and
    # state endpoints. Control edges and constant sources never extend it.
    value, previous = {}, {}
    for node in order:
        n = nodes[node]
        width = n["out_bits"]
        weight = min(width, 32)/8 + (3 if n["kind"] in SEQ_KINDS else 0)
        weight += 2 if graph.provenance.get(node, {}).get("operator") in ("$add", "$alu", "$mul") else 0
        if roles[node] in {"width_adapter", "interconnect"} or (nets.get(node) and nets[node].role in CONTROL | {"CONSTANT"}):
            weight = 0
        parent = max(parents[node], key=lambda p: (value[p], key(p)), default=None)
        value[node] = weight + (value[parent] if parent is not None else 0)
        previous[node] = parent
    end = max(order, key=lambda n: (value[n], key(n)), default=None)
    datapath = []
    while end is not None:
        datapath.append(end)
        end = previous[end]
    datapath.reverse()
    control = tuple(n.id for n in nets.values() if n.role in CONTROL)
    feedback = tuple(n.id for n in nets.values() if n.feedback)

    ranked = [(item, set(item.nodes)) for item in sorted(
        candidates, key=lambda item: (-item.confidence, -len(item.nodes), item.kind, item.nodes))]
    fallback = []

    def fill(region, types):
        remaining = set(region.nodes)
        if region.kind in ("repeat", "carry_chain"):
            field = "instances" if region.kind == "repeat" else "slices"
            for members in region.hints.get(field, ()):
                candidate = next((item for item, _ in types if item.nodes == tuple(members)), None)
                if candidate is None:
                    raise AssertionError(f"Missing verified {region.kind} member")
                subset = set(members)
                region.children.append(candidate)
                remaining -= subset
                fill(candidate, [(other, part) for other, part in types if part < subset])
        for candidate, members in types:
            if not members < set(region.nodes) or not members <= remaining:
                continue
            region.children.append(candidate)
            remaining -= members
            fill(candidate, [(other, subset) for other, subset in types if subset < members])
        rest = sorted(remaining, key=key)
        if len(rest) > 1 and region.kind in ("control_datapath", "functional_region"):
            unknown = new("unstructured", rest, .25, "insufficient disjoint structural evidence")
            fallback.append({"region": unknown.id, "nodes": rest, "layout": "local DAG",
                             "reason": unknown.provenance})
            region.children.append(unknown)
            region = unknown
        region.children.extend(new("primitive", (n,), 1.0, "TC-IR") for n in rest)

    root = new("control_datapath", order, 1.0, "word width, source, state and pin-aware data DAG",
               datapath=datapath, control=control, feedback=feedback)
    functional = new("functional_region", sorted(internal, key=key), .9, "internal schematic")
    if internal:
        # When an entire internal region matches one verified candidate, give
        # that candidate ownership instead of manufacturing a larger region.
        match = next((item for item, members in ranked if members == internal), functional)
        root.children.append(match)
        fill(match, ranked)
    root.children.extend(new("primitive", (n,), 1.0, "fixed-order external port")
                         for n in order if n not in internal)
    assert sorted(root.leaf_nodes()) == list(range(len(nodes)))
    regions = infer_regions(graph, nets, roles, MUXES, use_provenance=use_provenance)
    return Recognition(root, candidates, nets, tuple(datapath), control, feedback, fallback,
                       logical_buses, roles, regions)
