"""Logical lowering records with explicitly remappable physical references."""

from collections import Counter
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class MuxStep:
    level: int
    selection_range: tuple[int, int]
    inputs: tuple[int | None, int | None, int | None]
    output: int | None
    component: int | None
    disposition: str

    def remap(self, node_map):
        component = node_map.get(self.component)
        return replace(
            self, inputs=tuple(node_map.get(node) for node in self.inputs),
            output=node_map.get(self.output), component=component,
            disposition="pruned" if self.component is not None and component is None else self.disposition,
        )


@dataclass(frozen=True)
class MuxLowering:
    module: str
    cell: str
    operator: str
    location: str | None
    logical_width: int
    element_width: int
    depth: int
    steps: tuple[MuxStep, ...]
    output_offset: int = 0

    def remap(self, node_map):
        return replace(self, steps=tuple(step.remap(node_map) for step in self.steps))

    def selector_members(self):
        members = {}
        for step in self.steps:
            selector = step.inputs[0]
            if step.component is not None and selector is not None:
                if members.setdefault(step.level, selector) != selector:
                    return ()
        if len(set(members.values())) != len(members):
            return ()
        return tuple(sorted(members.items()))

    def issues(self, graph):
        if not self.steps or self.depth < 1 or self.logical_width < 1 or self.element_width < 1:
            return "invalid tree dimensions"
        nodes = graph.nodes
        for step in self.steps:
            lo, hi = step.selection_range
            if (not 0 <= step.level < self.depth or not 0 <= lo < hi <= 1 << self.depth
                    or hi - lo != 2 << step.level or lo % (hi - lo)):
                return "invalid logical selection range"
            refs = (*step.inputs, step.output, step.component)
            if any(node is not None and not 0 <= node < len(nodes) for node in refs):
                return "dangling physical reference"
            if step.component is not None:
                node = nodes[step.component]
                if (step.component != step.output or node["kind"] not in {"mux_word", "mux_bit"}
                        or tuple(node["inputs"]) != step.inputs or node["out_bits"] != self.element_width):
                    return "MUX record disagrees with physical pins"
        return None

    def region(self, graph):
        """Verify pins before proposing a geometry owning tree of live MUXes."""
        if self.issues(graph):
            return None
        live = {step.component: step for step in self.steps if step.component is not None}
        root = self.steps[-1].output
        if root not in live or len(live) < 2:
            return None
        branches = {}
        for component, step in live.items():
            children = list(dict.fromkeys(source for source in step.inputs[1:] if source in live))
            if any(live[source].level >= step.level for source in children):
                return None
            branches[component] = children
        parents = Counter(child for children in branches.values() for child in children)
        if root in parents or any(parents[node] != 1 for node in live if node != root):
            return None
        return root, branches, {component: step.level for component, step in live.items()}


def validate_provenance(graph):
    """Return stale structural records so consumers can fall back to real topology."""
    errors = {}
    for key, lowering in graph.mux_lowerings.items():
        if reason := lowering.issues(graph):
            errors[str(key)] = reason
    for key, lowering in graph.chunk_lowerings.items():
        offset = 0
        for chunk in lowering.chunks:
            refs = (*chunk.components, chunk.result, chunk.control_in, chunk.control_out)
            if any(node is not None and not 0 <= node < len(graph.nodes) for node in refs):
                errors[str(key)] = "dangling physical chunk reference"
                break
            if (chunk.offset != offset or chunk.width < 1
                    or chunk.result is not None and graph.out_width(chunk.result) != chunk.width):
                errors[str(key)] = "invalid physical chunk range"
                break
            offset += chunk.width
        else:
            if offset != lowering.width:
                errors[str(key)] = "incomplete logical chunk coverage"
    for cell, operation in graph.lowering_operations.items():
        if any(not 0 <= node < len(graph.nodes) for node in operation.components):
            errors[str(cell)] = "dangling operation component"
        for node, offset, width, repeated_bit in operation.output_spans:
            if node is not None and (not 0 <= node < len(graph.nodes)
                    or not 0 <= offset
                    or offset + (1 if repeated_bit else width) > graph.out_width(node)):
                errors[str(cell)] = "invalid logical output reference"
    return errors


@dataclass(frozen=True)
class ChunkStep:
    offset: int
    width: int
    result: int | None
    components: tuple[int, ...]
    control_in: int | None = None
    control_out: int | None = None

    def remap(self, node_map):
        return replace(
            self, result=node_map.get(self.result), control_in=node_map.get(self.control_in),
            control_out=node_map.get(self.control_out),
            components=tuple(dict.fromkeys(node_map[node] for node in self.components if node in node_map)),
        )


@dataclass(frozen=True)
class ChunkLowering:
    cell: str
    operator: str
    kind: str
    width: int
    chunks: tuple[ChunkStep, ...]
    stage: int = 0

    def remap(self, node_map):
        return replace(self, chunks=tuple(chunk.remap(node_map) for chunk in self.chunks))


def verified_chunk_members(graph, group):
    """Return layout members in logical chunk order, if the final wiring agrees."""
    nodes = graph.nodes
    offset = 0
    used = set()
    result = []
    previous = None
    for chunk in group.chunks:
        refs = (*chunk.components, chunk.result, chunk.control_in, chunk.control_out)
        if any(node is not None and not 0 <= node < len(nodes) for node in refs):
            return ()
        if (chunk.offset != offset or chunk.width < 1 or chunk.result is None
                or nodes[chunk.result]["out_bits"] != chunk.width):
            return ()
        offset += chunk.width
        if group.kind == "register_bank":
            node = nodes[chunk.result]
            if node["kind"] not in {"register_bit", "register_word"} or node["inputs"][0] != chunk.control_in:
                return ()
            if result and chunk.control_in != previous:
                return ()
            previous = chunk.control_in
            members = (chunk.result,)
        elif group.kind == "carry_chain":
            if chunk.control_in != previous:
                return ()
            if chunk.control_out is not None and nodes[chunk.control_out]["out_bits"] != 1:
                return ()
            members = tuple(node for node in chunk.components
                            if nodes[node]["kind"] not in {"constant", "static_indexer", "on", "off"})
            if chunk.control_in is not None:
                pending = [chunk.result]
                visited = set()
                allowed = set(chunk.components)
                while pending:
                    node = pending.pop()
                    if node == chunk.control_in:
                        break
                    if node not in visited and node in allowed:
                        visited.add(node)
                        pending.extend(nodes[node]["inputs"])
                else:
                    return ()
            previous = chunk.control_out
        else:
            node = nodes[chunk.result]
            if (chunk.result not in chunk.components
                    or chunk.control_in is not None and (
                        node["kind"] not in {"mux_bit", "mux_word"} or node["inputs"][0] != chunk.control_in
                    )):
                return ()
            members = (chunk.result,)
        if not members or used.intersection(members):
            return ()
        used.update(members)
        result.append(members)
    return tuple(result) if offset == group.width else ()


@dataclass(frozen=True)
class OperationLowering:
    module: str
    cell: str
    operator: str
    location: str | None
    inputs: tuple[tuple[str, int], ...]
    outputs: tuple[tuple[str, int], ...]
    strategy: str
    components: tuple[int, ...]
    output_spans: tuple[tuple[int | None, int, int, bool], ...]
    removed_components: int = 0

    def remap(self, node_map):
        surviving = tuple(dict.fromkeys(node_map[node] for node in self.components if node in node_map))
        return replace(self, components=surviving,
                       output_spans=tuple((node_map.get(node), offset, width, repeat)
                                          for node, offset, width, repeat in self.output_spans),
                       removed_components=self.removed_components + len(self.components) - len(surviving))
