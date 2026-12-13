"""Recursive module-region layout composed from verified structural boxes."""

from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import json
import math

from .tc_floorplan import Box, Floorplan, Grammar
from .tc_macro_plan import place_macros
from .tc_place import place_compact_grid


@dataclass
class HierarchyLayoutCache:
    templates: dict[str, dict] = field(default_factory=dict)
    hits: int = 0
    misses: int = 0

    def report(self):
        return {
            "templates": len(self.templates),
            "hits": self.hits,
            "misses": self.misses,
        }

def hierarchy_depths(graph):
    return max((len(path) for path in graph.instance_paths.values()), default=0)


def hierarchy_parent_strategies(graph, config):
    """Keep multiple parent searches for small/exhaustive work only."""
    if config.effort == "fast" or not graph.instance_paths:
        return ()
    top_scopes = {
        path[:1] for path in graph.instance_paths.values() if path
    }
    if len(top_scopes) < 2:
        return ("balanced",)
    if (config.effort != "thorough"
            and len(graph.nodes) > config.topology.flat_leaf_component_limit * 4):
        return ("balanced",)
    return ("balanced", "connectivity")


def hierarchy_floorplan(
    graph, recognition, config, *, max_depth=3, minimum_members=2,
    strategy="balanced", cache=None,
) -> Floorplan | None:
    """Compose module scopes bottom-up while retaining a structure-preserving base."""
    if strategy not in {"balanced", "connectivity"}:
        raise ValueError(f"Unknown hierarchy parent strategy: {strategy}")
    if not graph.instance_paths:
        return None
    from .tc_strategy import structured_columns

    width = max(3, min(32, round(math.sqrt(len(graph.nodes)) * .86)))
    base = structured_columns(graph, recognition, config, width)
    if base is None:
        base = Floorplan(
            place_compact_grid(graph, cols_target=width, pitch_y=8),
            {}, {}, {}, [], [], [], [],
        )
    if set(base.slots) != set(range(len(graph.nodes))):
        raise ValueError("Hierarchy base layout lost physical components")
    grammar = Grammar(graph, recognition, config, orientation="wide", compact=True)
    cache = cache or HierarchyLayoutCache()

    def make_box(nodes):
        nodes = tuple(sorted(nodes))
        if not nodes:
            return None
        members = set(nodes)
        xs = {base.slots[node][0] for node in nodes}
        ys = {base.slots[node][1] for node in nodes}
        x_index = {value: index for index, value in enumerate(sorted(xs))}
        y_index = {value: index for index, value in enumerate(sorted(ys))}
        return Box(
            {node: (x_index[base.slots[node][0]], y_index[base.slots[node][1]])
             for node in nodes},
            equidistant_x=[
                [x_index[coordinate] for coordinate in group]
                for group in base.equidistant_x
                if set(group) <= xs
            ],
            equidistant_y=[
                [y_index[coordinate] for coordinate in group]
                for group in base.equidistant_y
                if set(group) <= ys
            ],
        )

    paths = {}
    for node, path in graph.instance_paths.items():
        if path:
            paths[node] = path[:min(max_depth, len(path))]
    if not paths:
        return None
    # Physical ownership is independent of source provenance. Keep selected
    # rigid units at their deepest common ancestor (possibly the board root).
    from .tc_regions import RIGID, selected_regions
    # A one-node repeat has no relative offsets to preserve. Moving these
    # members to a common parent would erase independent module boundaries.
    rigid = [
        s for s in selected_regions(recognition.root)
        if s.kind in RIGID and (s.kind != "repeat" or
                                any(len(group) > 1 for group in s.hints.get("instances", ())))
    ]
    for item in rigid:
        evidence = [paths[node] for node in item.nodes if node in paths]
        if not evidence:
            continue
        scope = evidence[0]
        for path in evidence[1:]:
            while scope and path[:len(scope)] != scope:
                scope = scope[:-1]
        for node in item.nodes:
            paths[node] = scope
    members = defaultdict(list)
    children = defaultdict(set)
    for node, path in paths.items():
        for depth in range(1, len(path)+1):
            scope = path[:depth]
            members[scope].append(node)
            if depth > 1:
                children[scope[:-1]].add(scope)
    top_scopes = sorted(scope for scope in members if len(scope) == 1
                        and len(set(members[scope])) >= minimum_members)
    if not top_scopes and () not in paths.values():
        return None

    def dense_box(nodes):
        nodes = tuple(sorted(nodes))
        if not nodes:
            return None
        columns = max(1, math.ceil(math.sqrt(len(nodes))))
        return Box({node: (index % columns, index // columns)
                    for index, node in enumerate(nodes)})

    # Index once. A template lookup must not walk all unrelated modules.
    partitions_by_scope = defaultdict(list)
    for child, group in members.items():
        if len(group) >= minimum_members:
            for depth in range(1, len(child)+1):
                partitions_by_scope[child[:depth]].append((len(child)-depth, group))
    structures_by_scope = defaultdict(list)

    def index_structure(item):
        if item.nodes:
            path = paths.get(item.nodes[0], ())
            for depth in range(1, len(path)+1):
                owner = path[:depth]
                if not all(paths.get(n, ())[:depth] == owner for n in item.nodes):
                    break
                structures_by_scope[owner].append(item)
        for child in item.children:
            index_structure(child)

    index_structure(recognition.root)

    def signature(scope):
        nodes = tuple(sorted(set(members[scope])))
        index = {node: position for position, node in enumerate(nodes)}
        external = {}

        def source_key(source):
            if source in index:
                return index[source]
            return (external.setdefault(source, len(external)), graph.out_width(source))

        payload = []
        for node in nodes:
            info = graph.nodes[node]
            payload.append((
                info["kind"], info["bits"], info["out_bits"],
                (recognition.nets[node].role, recognition.nets[node].priority)
                if node in recognition.nets else None,
                tuple(info.get("settings", ())), info.get("custom_string", ""),
                tuple(source_key(source) for source in info["inputs"]),
            ))
        # Normalize child identities by membership, independent of instance names.
        partitions = sorted((depth, tuple(sorted(index[n] for n in group)))
                            for depth, group in partitions_by_scope[scope])
        structures = {}
        for item in structures_by_scope[scope]:
            groups = tuple(tuple(tuple(index[n] for n in group) for group in item.hints.get(key, ()))
                           for key in ("instances", "slices", "compiler_chunks"))
            structures[item.id] = (item.kind, tuple(index[n] for n in item.nodes),
                                   groups, tuple(map(tuple, item.hints.get("local_axes", ()))))
        raw = json.dumps((payload, partitions, sorted(structures.values()), config.layout.style),
                         separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest(), nodes, structures

    def reuse(template, ordered, structures, scope):
        # Never translate cached metadata in place. Each instance owns its guides.
        node_map = dict(zip(template["nodes"], ordered, strict=True))
        combined = deepcopy(template["box"])
        combined.slots = {node_map[n]: point for n, point in combined.slots.items()}
        frame_ids = {key: identity for identity, key in structures.items()}
        combined.frames = {frame_ids[template["structures"][key]]: bounds
                           for key, bounds in combined.frames.items()}
        for guide in combined.guides:
            for field in ("node", "root", "auxiliary", "anchor"):
                if field in guide:
                    guide[field] = node_map[guide[field]]
            for field in ("nodes", "members", "branches", "sinks"):
                values = guide.get(field)
                if isinstance(values, (tuple, list)):
                    guide[field] = type(values)(node_map[n] for n in values)
            for edge in guide.get("edges", ()):
                edge["net"] = node_map[edge["net"]]
            if guide["kind"] == "hierarchy_macro":
                depth = guide["depth"] - template["depth"] + len(scope)
                guide.update(depth=depth, scope=paths[guide["members"][0]][:depth],
                             template_role="reused")
        return combined

    def compose(scope):
        template_signature, ordered, structures = signature(scope)
        if template_signature in cache.templates:
            cache.hits += 1
            return reuse(cache.templates[template_signature], ordered, structures, scope)
        scoped_children = sorted(
            child for child in children.get(scope, ())
            if len(set(members[child])) >= minimum_members
        )
        child_boxes = [compose(child) for child in scoped_children]
        claimed = {
            node for child in scoped_children for node in set(members[child])
        }
        direct = set(members[scope])-claimed
        local_boxes = []
        for structure in rigid:
            nodes = set(structure.nodes)
            if not nodes or not nodes <= direct:
                continue
            box = grammar.layout(structure)
            points = [box.slots[node] for node in structure.nodes]
            xs = {point[0] for point in points}
            ys = {point[1] for point in points}
            if len(xs) == 1 and len(ys) > 1:
                box.equidistant_y.append(list(range(min(ys), max(ys)+1)))
            elif len(ys) == 1 and len(xs) > 1:
                box.equidistant_x.append(list(range(min(xs), max(xs)+1)))
            local_boxes.append(box)
            direct -= nodes
        for item in recognition.root.children:
            nodes = set(item.nodes)
            if nodes and nodes <= direct:
                box = grammar.layout(item)
                local_boxes.append(box)
                direct -= nodes
        residual = dense_box(direct)
        boxes = [*child_boxes, *local_boxes, *((residual,) if residual else ())]
        if not boxes:
            boxes = [dense_box(members[scope])]
        combined = place_macros(
            grammar, recognition.root, boxes, compact=True,
            orientation="wide", schematic=True,
        )
        cache.misses += 1
        combined.guides.append({
            "kind": "hierarchy_macro", "scope": scope, "depth": len(scope),
            "members": tuple(sorted(set(members[scope]))),
            "child_count": len(boxes), "layout": "independent",
            "template_signature": template_signature, "template_role": "representative",
        })
        cache.templates[template_signature] = {
            "nodes": ordered, "depth": len(scope), "structures": structures,
            "box": deepcopy(combined),
        }
        return combined

    top_boxes = [compose(scope) for scope in top_scopes]
    claimed = {node for scope in top_scopes for node in set(members[scope])}
    free = set(range(len(graph.nodes)))-claimed
    for item in rigid:
        if set(item.nodes) <= free:
            top_boxes.append(grammar.layout(item))
            free.difference_update(item.nodes)
    for item in recognition.root.children:
        nodes = set(item.nodes) & free
        if nodes:
            top_boxes.append(make_box(nodes))
            free -= nodes
    top_boxes.extend(make_box((node,)) for node in sorted(free))
    top_boxes = [box for box in top_boxes if box is not None]
    if strategy == "connectivity":
        top = place_macros(
            grammar, recognition.root, top_boxes, compact=True,
            orientation="wide",
        )
    else:
        top = grammar.aspect_grid(top_boxes, aspect=1.2, column_major=False)
    top.guides.append({
        "kind": "hierarchy_parent", "strategy": strategy,
        "box_count": len(top_boxes), "scope_count": len(top_scopes),
        "cache": cache.report(),
    })
    top.guides.append({
        "kind": "hierarchy_root",
        "scopes": [list(scope) for scope in top_scopes],
        "free_boxes": len(top_boxes)-len(top_scopes),
        "nodes": len(top.slots),
    })
    for structure in rigid:
        if not all(node in top.slots for node in structure.nodes):
            continue
        points = [top.slots[node] for node in structure.nodes]
        xs = {point[0] for point in points}
        ys = {point[1] for point in points}
        if len(xs) == 1 and len(ys) > 1:
            group = sorted(ys)
            if group not in top.equidistant_y:
                top.equidistant_y.append(group)
        elif len(ys) == 1 and len(xs) > 1:
            group = sorted(xs)
            if group not in top.equidistant_x:
                top.equidistant_x.append(group)
    x_index = {
        value: index for index, value in enumerate(sorted({x for x, _ in top.slots.values()}))
    }
    y_index = {
        value: index for index, value in enumerate(sorted({y for _, y in top.slots.values()}))
    }
    slots = {node: (x_index[x], y_index[y]) for node, (x, y) in top.slots.items()}
    frames = {
        name: (x_index[x0], y_index[y0], x_index[x1], y_index[y1])
        for name, (x0, y0, x1, y1) in top.frames.items()
    }
    equidistant_x = [
        [x_index[value] for value in group] for group in top.equidistant_x
    ]
    equidistant_y = [
        [y_index[value] for value in group] for group in top.equidistant_y
    ]
    return Floorplan(
        slots, frames, {}, {}, equidistant_x, equidistant_y,
        top.guides, [],
    )


def hierarchy_scope_report(graph):
    """Deterministic module-scope ownership report without changing the netlist."""
    nodes = defaultdict(list)
    for node, path in graph.instance_paths.items():
        for depth in range(1, len(path)+1):
            nodes[path[:depth]].append(node)
    return [
        {
            "scope": list(scope),
            "depth": len(scope),
            "members": sorted(members),
            "member_count": len(members),
        }
        for scope, members in sorted(nodes.items(), key=lambda item: (len(item[0]), item[0]))
        if len(members) >= 2
    ]
