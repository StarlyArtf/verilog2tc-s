"""Compositional relative placement for recognized schematic structures."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
import math
from statistics import median

from .tc_search_budget import timed
from .tc_layout_config import LayoutConfig
from .tc_layout_invariants import check_invariants, mandatory_failures
from .tc_primitives import PIN_LAYOUT, live_inputs
from .tc_routing_skeleton import build_skeleton
from .tc_structure import CONTROL, Recognition, Structure


@dataclass
class Box:
    slots: dict[int, tuple[int, int]]
    frames: dict[str, tuple[int, int, int, int]] = field(default_factory=dict)
    equidistant_x: list[list[int]] = field(default_factory=list)
    equidistant_y: list[list[int]] = field(default_factory=list)
    guides: list[dict] = field(default_factory=list)

    @property
    def bounds(self):
        xs, ys = zip(*self.slots.values()) if self.slots else ((0,), (0,))
        return min(xs), min(ys), max(xs), max(ys)

    @property
    def width(self):
        x0, _, x1, _ = self.bounds
        return x1 - x0 + 1

    @property
    def height(self):
        _, y0, _, y1 = self.bounds
        return y1 - y0 + 1

    def insert(self, other, x, y):
        """Place a child's local origin at the requested relative coordinate."""
        x0, y0, _, _ = other.bounds
        dx, dy = x - x0, y - y0
        self.slots.update({n: (u + dx, v + dy) for n,(u,v) in other.slots.items()})
        self.frames.update({n: (a+dx, b+dy, c+dx, d+dy) for n,(a,b,c,d) in other.frames.items()})
        self.equidistant_x.extend([i + dx for i in group] for group in other.equidistant_x)
        self.equidistant_y.extend([i + dy for i in group] for group in other.equidistant_y)
        self.guides.extend(other.guides)


@dataclass
class Floorplan:
    slots: dict[int, tuple[int, int]]
    frames: dict[str, tuple[int, int, int, int]]
    column_gaps: dict[int, int]
    row_gaps: dict[int, int]
    equidistant_x: list[list[int]]
    equidistant_y: list[list[int]]
    guides: list[dict]
    invariants: list = field(default_factory=list)


class Grammar:
    def __init__(self, graph, recognition: Recognition, config: LayoutConfig, *,
                 orientation: str, compact: bool = False):
        self.graph = graph
        self.recognition = recognition
        self.config = config
        self.orientation = orientation
        self.compact = compact
        self.nodes = graph.nodes
        self.path_rank = {n: i for i, n in enumerate(recognition.datapath)}
        self.level = {}
        for node in graph.topo_order():
            n = self.nodes[node]
            parents = live_inputs(n)
            self.level[node] = max((self.level.get(a, -1)+1 for a in parents), default=0)

    def _lane_gap(self, left: Box, right: Box):
        # Relative spacing demand is separate from the physical pin escape and
        # track counts, which are measured by the router after floorplanning.
        a, b = set(left.slots), set(right.slots)
        demand = sum(
            any(p.node in b for p in self.recognition.nets[n].sinks)
            for n in (a & self.recognition.nets.keys())
        )
        return 1 + min(2, demand // 6)

    def sequence(self, children: list[Box], *, align: list[int] | None = None) -> Box:
        result, cursor = Box({}), 0
        for i, child in enumerate(children):
            _, ymin, _, _ = child.bounds
            datum = (align[i] - ymin) if align is not None else (child.height-1)//2
            result.insert(child, cursor, -datum)
            cursor += child.width
            if i+1 < len(children):
                cursor += self._lane_gap(child, children[i+1]) - 1
        return result

    def parallel(self, children: list[Box], *, pitch=None) -> Box:
        result, cursor = Box({}), 0
        if not children:
            return result
        span = max(b.width for b in children)
        for b in children:
            result.insert(b, span - b.width, cursor)
            cursor += pitch if pitch is not None else b.height + int(b.height > 3)
        return result

    def grid(self, children: list[Box], columns: int, *, column_major: bool) -> Box:
        """Pack logical stages into a reading-order grid without changing flow order."""
        result = Box({})
        if not children:
            return result
        columns = max(1, min(columns, len(children)))
        rows = math.ceil(len(children) / columns)
        matrix = [[None] * columns for _ in range(rows)]
        for index, child in enumerate(children):
            if column_major:
                column, row = divmod(index, rows)
            else:
                row, column = divmod(index, columns)
            matrix[row][column] = child
        column_widths = [
            max((matrix[row][column].width for row in range(rows)
                 if matrix[row][column] is not None), default=0)
            for column in range(columns)
        ]
        row_heights = [
            max((child.height for child in row if child is not None), default=0)
            for row in matrix
        ]
        x_offsets, cursor = [], 0
        for width in column_widths:
            x_offsets.append(cursor)
            cursor += width + 1
        y_offsets, cursor = [], 0
        for height in row_heights:
            y_offsets.append(cursor)
            cursor += height + 1
        for row, cells in enumerate(matrix):
            for column, child in enumerate(cells):
                if child is not None:
                    result.insert(child, x_offsets[column], y_offsets[row])
        result.guides.append({
            "kind": "stage_grid",
            "columns": columns,
            "rows": rows,
            "reading_order": "column-major" if column_major else "row-major",
        })
        return result

    def aspect_grid(self, children: list[Box], *, aspect: float, column_major: bool) -> Box:
        """Choose the grid column count whose measured footprint best matches an aspect."""
        if len(children) <= 2:
            return self.sequence(children) if aspect >= 1 else self.parallel(children)
        def rank(candidate):
            occupied_columns = len({x for x, _ in candidate.slots.values()})
            occupied_rows = len({y for _, y in candidate.slots.values()})
            ratio = (occupied_columns + 1) / (occupied_rows + 1)
            density = len(candidate.slots) / max(1, occupied_columns * occupied_rows)
            return (abs(math.log(ratio / aspect)) + 0.55*(1-density),
                    abs(math.log(ratio / aspect)),
                    occupied_columns * occupied_rows)

        best = None
        for columns in range(2, len(children) + 1):
            candidate = self.grid(children, columns, column_major=column_major)
            score = rank(candidate)
            if best is None or (score, columns) < (best[0], best[2]):
                best = score, candidate, columns
        # A shelf pack removes the empty cells caused by a globally sized
        # matrix column and is especially effective for mixed one-node and
        # large tree regions. Compare both and keep the better measured form.
        maximum = max(child.width for child in children)
        total = sum(child.width + 1 for child in children)
        targets = {round(maximum + (total-maximum)*index/48) for index in range(49)}
        for width in sorted(targets):
            candidate = self._shelf(children, width)
            score = rank(candidate)
            if (score, width) < (best[0], best[2]):
                best = score, candidate, width
        return best[1]

    def _shelf(self, children: list[Box], width: int) -> Box:
        """Ordered shelf packing with a topology-independent local boundary."""
        result = Box({})
        x = y = height = 0
        for child in children:
            if x and x + child.width > width:
                x, y, height = 0, y + height + 1, 0
            result.insert(child, x, y)
            x += child.width + 1
            height = max(height, child.height)
        result.guides.append({"kind": "shelf", "width": width})
        return result

    def repeat(self, children: list[Box], along_x: bool) -> Box:
        result = Box({})
        if not children:
            return result
        width = max(b.width for b in children)
        height = max(b.height for b in children)
        for i, child in enumerate(children):
            result.insert(child, i*width if along_x else 0, 0 if along_x else i*height)
        if along_x:
            result.equidistant_x += [[i*width+x for i in range(len(children))] for x in range(width)]
        else:
            result.equidistant_y += [[i*height+y for i in range(len(children))] for y in range(height)]
        return result

    def tree(self, root: int, branches: dict[int, list[int]]) -> Box:
        children = [self.tree(i, branches) for i in branches.get(root, ())]
        if not children:
            return Box({root:(0,0)})
        fan = self.parallel(children)
        sx, sy, ex, ey = fan.bounds
        root_at = (ex+1, (sy+ey)//2)
        fan.slots[root] = root_at
        fan.guides.append({"kind":"fanin", "root":root, "branches":list(branches[root])})
        return fan

    def _layout_local(self, structure, children):
        """Local DAG fallback, contained by the surrounding semantic region."""
        columns = defaultdict(list)
        control = []
        for b in children:
            local = list(b.slots)
            score = min(self.level[n] for n in local)
            if all(n in self.recognition.control for n in local):
                control.append(b)
            else:
                columns[score].append(b)
        sections = []
        for level in sorted(columns):
            members = columns[level]
            members.sort(key=lambda b: (min((self.path_rank.get(n, math.inf) for n in b.slots)), min(b.slots)))
            # A logical level can contain hundreds of independent bit lanes.
            # Lay out that level as its own compact matrix before composing
            # levels; stacking all bit lanes in one dimension recreates the
            # component-centric ordering this engine is replacing.
            if len(members) == 1:
                sections.append(members[0])
            elif self.orientation == "wide":
                sections.append(self.aspect_grid(members, aspect=2.0, column_major=False))
            else:
                sections.append(self.aspect_grid(members, aspect=0.5, column_major=True))
        if len(sections) <= 2:
            result = self.sequence(sections)
        elif self.orientation == "wide":
            # Bound both dimensions. A chain of 100 independent logical
            # columns is not a wide schematic; a row-major stage grid keeps a
            # landscape reading order while retaining stage adjacency.
            result = self.aspect_grid(sections, aspect=2.0, column_major=False)
        else:
            # Tall candidates read by logical stages down a column, then
            # continue at the top of the next column.
            result = self.aspect_grid(sections, aspect=0.5, column_major=True)
        if control:
            lane = self.sequence(control)
            _, min_y, _, _ = result.bounds
            result.insert(lane, 0, min_y - lane.height - 1)
            result.guides.append({"kind":"control_lane","nodes":list(lane.slots)})
        return result

    def layout(self, structure: Structure) -> Box:
        kind = structure.kind
        if kind == "primitive":
            result = Box({structure.nodes[0]: (0,0)})
        elif kind == "bit_slice":
            prop, generate, total, mix, carry = structure.nodes
            result = Box({prop:(0,1), generate:(0,2), total:(1,0), mix:(1,2), carry:(2,2)})
            result.guides.append({"kind":"carry","node":carry})
        elif kind == "carry_chain" and "compiler_chunks" in structure.hints:
            chunks = []
            for nodes in structure.hints["compiler_chunks"]:
                stages = defaultdict(list)
                for node in nodes:
                    stages[self.level[node]].append(Box({node: (0, 0)}))
                chunks.append(self.sequence([self.parallel(stages[level]) for level in sorted(stages)]))
            result = self.sequence(chunks)
            result.guides.append({"kind": "carry_spine", "nodes": list(structure.nodes)})
        elif kind == "carry_chain":
            slices = {s.nodes: s for s in structure.children if s.kind == "bit_slice"}
            repeated = [self.layout(slices[tuple(nodes)]) for nodes in structure.hints["slices"]]
            result = self.repeat(repeated, True)
            result.guides.append({"kind":"carry_spine", "nodes":[nodes[-1] for nodes in structure.hints["slices"]]})
        elif kind == "mux_tree":
            result = self.tree(structure.hints["root"], structure.hints["branches"])
            if levels := structure.hints.get("levels"):
                result.slots = {node: (levels[node], y) for node, (_, y) in result.slots.items()}
        elif kind in ("tree","fanin"):
            branches = structure.hints["branches"]
            result = self.tree(structure.hints["root"], {structure.hints["root"]: branches})
        elif kind == "fanout":
            root = structure.hints["root"]
            result = self.parallel([Box({s:(0,0)}) for s in structure.nodes if s != root])
            result.slots[root] = (-1, (result.height-1)//2)
            result.guides.append({"kind":"fanout","root":root,"sinks":[s for s in structure.nodes if s != root]})
        elif kind in ("parallel_slice", "barrel_shifter"):
            result = self.repeat([Box({n: (0, 0)}) for n in structure.nodes], along_x=False)
        elif kind == "register_bank":
            result = self.repeat([Box({n:(0,0)}) for n in structure.nodes], along_x=False)
            result.guides.append({"kind":"register_bank","nodes":list(structure.nodes)})
        elif kind == "repeat":
            order = {tuple(n): i for i, n in enumerate(structure.hints["instances"])}
            children = sorted(structure.children, key=lambda child: order[child.nodes])
            exemplar = self.layout(children[0])
            # Recognition proved a port-labelled bijection, so copy positions
            # by correspondence. Each instance still owns different TC nodes.
            copies = [
                Box({n: exemplar.slots[source] for source,n in zip(children[0].nodes, child.nodes, strict=True)})
                for child in children
            ]
            result = self.repeat(copies, along_x=False)
        elif kind == "attach":
            aux, _ = structure.nodes
            anchor = structure.hints["anchor"]
            if structure.hints.get("output_adapter"):
                result = Box({anchor: (0, 0), aux: (1, 0)})
            else:
                result = Box({anchor:(1,0),aux:(0,0 if self.nodes[aux]["kind"]=="not_bit" else -1)})
            result.guides.append({"kind":"attach","auxiliary":aux,"anchor":anchor})
        elif kind == "chain":
            # Compose every link in traversal order and line up its native pin
            # axis. The detailed router selects a direct segment if possible.
            result = self.sequence([Box({n:(0,0)}) for n in structure.nodes])
            result.guides.append({"kind":"sequence","nodes":structure.nodes})
        elif kind == "feedback":
            result = self.sequence([Box({n:(0,0)}) for n in structure.nodes])
            result.guides.append({"kind":"feedback_return","nodes":structure.nodes})
        elif kind == "fork_join":
            source, target = structure.hints["entry"], structure.hints["root"]
            inner = [b for child in structure.children if child.nodes != (source,) and child.nodes != (target,)
                     for b in [self.layout(child)]]
            if any(source in b.slots or target in b.slots for b in inner):
                result = self._layout_local(structure, [self.layout(c) for c in structure.children])
            else:
                stages = defaultdict(list)
                for b in inner:
                    stages[min(self.level[n] for n in b.slots)].append(b)
                result = self.sequence([Box({source:(0,0)}),
                                        *(self.parallel(stages[i]) for i in sorted(stages)),
                                        Box({target:(0,0)})])
        elif kind in ("functional_region", "control_datapath") and self.orientation == "wide":
            from .tc_macro_plan import place_macros
            children = [self.layout(child) for child in structure.children]
            result = place_macros(
                self, structure, children, compact=self.compact,
                orientation=self.orientation,
            )
        else:
            result = self._layout_local(structure, [self.layout(child) for child in structure.children])
        if kind == "unstructured" and self.compact and result.slots:
            # Only regions without a stronger structural explanation may be
            # freely repacked. Rigid and semi-rigid regions never enter this
            # branch.
            ordered = sorted(result.slots, key=lambda node: (
                result.slots[node][1], result.slots[node][0], node))
            columns = max(1, math.ceil(math.sqrt(len(ordered))))
            result.slots = {
                node: (index % columns, index // columns)
                for index, node in enumerate(ordered)
            }
            result.guides.append({"kind": "flexible_dense_pack", "nodes": len(ordered)})
        if kind != "primitive":
            result.frames[structure.id] = result.bounds
        if set(result.slots) != set(structure.nodes):
            raise AssertionError(f"Schematic grammar lost part of {kind}")
        return result


@timed("placement")
def plan(graph, recognition: Recognition, config: LayoutConfig, *, orientation="wide",
         compact: bool = False) -> Floorplan:
    grammar = Grammar(graph, recognition, config, orientation=orientation, compact=compact)
    groups = recognition.root.children
    core = [grammar.layout(g) for g in groups if g.kind != "primitive"]
    result = grammar.sequence(core)
    if compact:
        # Structure-preserving legalization may translate whole regions and
        # reduce their gaps, but never reindex leaf components globally.
        result.guides.append({"kind": "structure_preserving_compaction",
                              "orientation": orientation, "nodes": len(result.slots)})
    # Auxiliary constants and simple selectors serve a local consumer. Pull
    # them to a free adjacent cell after the recursive structure layout; this
    # preserves their exact electrical ownership while avoiding a synthetic
    # layer or column just for local support logic.
    occupied = set(result.slots.values())
    for item in recognition.structures:
        if item.kind != "attach":
            continue
        auxiliary, anchor = item.nodes
        if graph.nodes[auxiliary]["kind"] not in {"constant", "on", "off"}:
            continue
        if auxiliary not in result.slots or anchor not in result.slots:
            continue
        x, y = result.slots[anchor]
        old = result.slots[auxiliary]
        occupied.discard(old)
        for candidate in ((x-1, y), (x, y+1), (x, y-1), (x+1, y),
                          (x-1, y-1), (x-1, y+1), (x+1, y-1), (x+1, y+1)):
            if candidate not in occupied:
                result.slots[auxiliary] = candidate
                occupied.add(candidate)
                break
        else:
            occupied.add(old)
    # Frames are diagnostics and relative constraints, so refresh them after
    # local attachment compaction.
    all_structures = {item.id: item for item in (recognition.root, *recognition.structures)}
    result.frames = {name: frame for name, frame in result.frames.items()
                     if name in all_structures}
    for item in all_structures.values():
        if not all(node in result.slots for node in item.nodes):
            continue
        points = [result.slots[node] for node in item.nodes]
        result.frames[item.id] = (
            min(x for x, _ in points), min(y for _, y in points),
            max(x for x, _ in points), max(y for _, y in points),
        )
    x0, y0, x1, y1 = result.bounds
    center = int(median([result.slots[n][1] for n in recognition.datapath if n in result.slots]
                        or [(y0+y1)//2]))
    occupied = set(result.slots.values())
    sinks = {
        net.id: [pin.node for pin in net.sinks]
        for net in recognition.nets.values()
    }
    ordered_chunks = {label: port.name for port in graph.port_bundles.values()
                      if len(port.chunks) > 1 for label, _, _ in port.chunks}
    previous_chunk_row = {}
    for kind, x, direction in (("cc_input", x0-1, -1), ("cc_output", x1+1, 1)):
        ports = [n["id"] for n in graph.nodes if n["kind"] == kind]
        # A wide design can have more ports than core rows. Wrap excess
        # singles onto the top/bottom edge instead of stacking hidden columns.
        if (config.canvas_target == "foundry" and orientation == "wide"
                and not ordered_chunks and core):
            columns = sorted({u for u, _ in occupied if x0 <= u <= x1},
                             reverse=kind == "cc_output")
            capacity = len({v for _, v in occupied if y0 <= v <= y1})
            overflow = max(0, len(ports) - capacity)
            edge = ((u, v) for v in (y0-1, y1+1) for u in columns
                    if (u, v) not in occupied)
            for node, point in zip(ports[capacity:], edge):
                result.slots[node] = point
                occupied.add(point)
            if overflow:
                ports = [node for node in ports if node not in result.slots]
        for node in ports:
            if kind == "cc_output":
                relatives = [graph.nodes[node]["inputs"][0]]
            else:
                relatives = sinks.get(node, [])
            relative_rows = [result.slots[n][1] for n in relatives
                             if n in result.slots]
            preferred = round(median(relative_rows)) if relative_rows else center
            label = graph.nodes[node]["label"]
            bundle = ordered_chunks.get(label)
            if bundle is not None:
                row = previous_chunk_row.get(bundle, preferred-1) + 1
                while (x, row) in occupied:
                    row += 1
                result.slots[node] = x, row
                occupied.add((x, row))
                previous_chunk_row[bundle] = row
                continue
            # Foundry ports sharing a preferred row must not hide each
            # other behind multiple columns. Pick the closest free edge row.
            ranks = 1 if config.canvas_target == "foundry" else len(ports) + 1
            candidates = ((x + direction*rank, row)
                          for distance in range(len(graph.nodes) + 1)
                          for rank in range(ranks)
                          for row in ((preferred-distance, preferred+distance)
                                      if distance else (preferred,)))
            position = next(point for point in candidates if point not in occupied)
            result.slots[node] = position
            occupied.add(position)
    if len(set(result.slots.values())) != len(graph.nodes):
        raise AssertionError("Overlapping relative component anchors")

    # Reserve additional separation between disjoint functional regions and
    # calculate demand for each boundary from real multi-terminal nets.
    xi = sorted({x for x, _ in result.slots.values()})
    yi = sorted({y for _, y in result.slots.values()})
    xs, ys = {x:i for i,x in enumerate(xi)}, {y:i for i,y in enumerate(yi)}
    slots = {node:(xs[x],ys[y]) for node,(x,y) in result.slots.items()}
    result.guides.append(build_skeleton(recognition, slots))
    invariants = check_invariants(graph, recognition, slots)
    failures = mandatory_failures(invariants)
    if compact and failures:
        raise AssertionError(
            "Structure-preserving compaction violated "
            + ", ".join(f"{item.kind}:{item.name}" for item in failures)
        )
    load_x, load_y = Counter(), Counter()
    for net in recognition.nets.values():
        points = [slots[net.id], *(slots[p.node] for p in net.sinks)]
        xlo,xhi = min(p[0] for p in points), max(p[0] for p in points)
        ylo,yhi = min(p[1] for p in points), max(p[1] for p in points)
        load_x.update(range(xlo,xhi))
        load_y.update(range(ylo,yhi))
    bounds = {name: (xs[a],ys[b],xs[c],ys[d]) for name,(a,b,c,d) in result.frames.items()}
    # Track capacity expands with connectivity. Frame edges reserve an extra
    # gap only when there is a real adjacent region boundary.
    lefts = {bounds[id][0] for id in bounds}
    rights = {bounds[id][2] for id in bounds}
    gap_x = {i: min(6, num//14) + (2 if i in rights and i+1 in lefts else 0)
             for i,num in load_x.items()}
    gap_y = {i: min(4, num//18) for i,num in load_y.items()}
    equal_x = [[xs[x] for x in group if x in xs] for group in result.equidistant_x]
    equal_y = [[ys[y] for y in group if y in ys] for group in result.equidistant_y]
    return Floorplan(slots,bounds,gap_x,gap_y,equal_x,equal_y,result.guides,invariants)


@dataclass
class SchematicFloorplan:
    seeds: dict
    ports: dict
    region_of: dict
    regions: dict
    core: tuple
    gaps: tuple
    pitch: int
    locked: frozenset
    forward: frozenset
    tracks: dict = field(default_factory=dict)
    canvas_trials: list = field(default_factory=list)

    def bind_ports(self, interface, positions, rotations=None):
        limits = self.core[0] - self.gaps[0] - 3, self.core[2] + self.gaps[1] + 3
        planned = interface.place(dict(positions), limits=limits, rotations=rotations)
        self.ports = {i: planned[i] for i in self.ports}

    def allows(self, node, position, shape, rotation):
        from .tc_layout_invariants import footprint_bounds

        if node in self.ports:
            return position == self.ports[node] and rotation == 0
        sx, sy = self.seeds[node]
        dx, dy = 0 if node in self.locked else 2, 0 if node in self.locked else 3
        if abs(sx-position[0]) > dx or abs(sy-position[1]) > dy:
            return False
        x0, y0, x1, y1 = footprint_bounds((shape,))
        left, top, right, bottom = self.regions[self.region_of[node]]
        return left <= x0 <= x1 <= right and top <= y0 <= y1 <= bottom

    def debug_regions(self):
        from .tc_geometry import footprint
        from .tc_layout_invariants import footprint_bounds

        regions = {"Internal Datapath": self.core, **self.regions}
        for kind, name, side in (("cc_input", "Input Boundary", 0),
                                 ("cc_output", "Output Boundary", 1)):
            nodes = [n for n in self.ports if self.region_of[n] == kind]
            if nodes:
                box = footprint_bounds(footprint(kind, self.ports[n]) for n in nodes)
                regions[name] = box
                edge = (box[2], self.core[0]-1) if side == 0 else (self.core[2]+1, box[0])
                regions[name + " Access"] = (
                    edge[0], min(box[1], self.core[1]), edge[1], max(box[3], self.core[3])
                )
        return regions


def schematic_plan(graph, recognition, config):
    """Reserve physical regions first. Grammar coordinates are guides for local search."""
    from .tc_layout_invariants import PORT_KINDS
    from .tc_primitives import DECODER_PIN, DECODER_PINS

    grammar = Grammar(graph, recognition, config, orientation="wide")
    from .tc_macro_plan import place_macros

    decoder_groups = defaultdict(list)
    for node in graph.nodes:
        if node["kind"] == DECODER_PIN:
            decoder_groups[node["inputs"][0]].append(node["id"])
    decoder_nodes = set(decoder_groups) | {n for pins in decoder_groups.values() for n in pins}

    def units(item):
        if (item.kind in {"carry_chain", "repeat", "register_bank", "chain", "mux_tree", "attach", "parallel_slice", "barrel_shifter"}
                and not decoder_nodes.intersection(item.nodes)):
            yield item
        elif item.children:
            for child in item.children:
                yield from units(child)
        elif item.nodes and graph.nodes[item.nodes[0]]["kind"] in DECODER_PINS:
            owner = item.nodes[0]
            yield replace(item, kind="decoder_bank", nodes=(owner, *decoder_groups[owner]))
        elif item.nodes and graph.nodes[item.nodes[0]]["kind"] not in PORT_KINDS | {DECODER_PIN}:
            yield item

    groups = list(units(recognition.root))
    boxes = [Box(dict.fromkeys(group.nodes, (0, 0))) if group.kind == "decoder_bank"
             else grammar.layout(group) for group in groups]
    from .tc_workshop import CANVASES, dimensions, require_size

    pitch = max(10, config.layout.component_spacing + config.layout.pin_clearance + 6)
    side = CANVASES[config.canvas_target][1]
    trials = []
    closest = None
    legal = []
    # Keep whole stages intact. A folded variant must regenerate its own
    # seed geometry, boundary ports and (later) track reservations.
    from .tc_pin_map import pin_plan
    interface = pin_plan(graph)
    pin_error = None
    widths = (None, side // pitch, side * 3 // (4*pitch), side // (2*pitch), side // (3*pitch))
    seen = set()
    for width in widths:
        raw = place_macros(grammar, recognition.root, boxes, schematic=True, row_limit=width)
        key = tuple(sorted(raw.slots.items()))
        if key in seen:
            continue
        seen.add(key)
        trial_pitch = pitch
        if interface and raw.slots:
            axes = zip(*raw.slots.values())
            span = max(max(axis)-min(axis) for axis in axes)
            trial_pitch = max(8, min(pitch, (side-56)//max(1, span)))
        plan = _schematic_geometry(graph, recognition, config, groups, raw, trial_pitch, decoder_groups, decoder_nodes)
        if interface:
            try:
                plan.bind_ports(interface, plan.seeds)
            except AssertionError as error:
                pin_error = error
                trials.append(dict(row_limit=width, fits=False, error=str(error)))
                continue
        bounds = schematic_bounds(graph, plan.seeds | plan.ports, config)
        w, h = dimensions(bounds)
        trials.append(dict(row_limit=width, width=w, height=h, fits=max(w, h) <= side))
        if max(w, h) <= side:
            positions = plan.seeds | plan.ports
            hpwl = sum(sum(max(axis) - min(axis) for axis in zip(
                *(positions[pin.node] for pin in (net.driver, *net.sinks))))
                for net in recognition.nets.values())
            trials[-1]["hpwl"] = hpwl
            legal.append(((hpwl, w*h), plan, trials[-1]))
            if width is None:
                break
        elif closest is None or max(w, h) < max(dimensions(closest)):
            closest = bounds
    if not legal:
        if pin_error is not None:
            raise pin_error
        require_size(closest, target=config.canvas_target)
    _, plan, selected = min(legal, key=lambda item: item[0])
    selected["selected"] = True
    plan.canvas_trials = trials
    return plan


def schematic_bounds(graph, positions, config, rotations=None, wires=()):
    from .tc_architecture import test_device
    from .tc_route import build_tc_comps
    from .tc_validation import physical_components
    from .tc_workshop import bounds

    parts = physical_components(build_tc_comps(graph, positions, rotations=rotations))
    if config.canvas_target == "architecture":
        parts = [test_device(part, keep_pin=True) for part in parts]
    return bounds(parts, wires)


def _schematic_geometry(graph, recognition, config, groups, raw, pitch, decoder_groups, decoder_nodes):
    from .tc_geometry import layout_footprint as footprint
    from .tc_layout_invariants import PORT_KINDS, footprint_bounds, port_order
    from .tc_primitives import DECODER_PINS

    seeds = {node: (x*pitch, y*pitch) for node, (x, y) in raw.slots.items()
             if graph.nodes[node]["kind"] not in PORT_KINDS}
    for owner, pins in decoder_groups.items():
        x, y = seeds[owner]
        outputs = DECODER_PINS[graph.nodes[owner]["kind"]]
        for pin in pins:
            dx, dy = outputs[graph.nodes[pin]["settings"][0]]
            seeds[pin] = (x+dx, y+dy)

    region_of, regions = {}, {}
    for index, group in enumerate(groups, 1):
        members = [node for node in group.nodes if node in seeds]
        if not members:
            continue
        control = all(node in recognition.control for node in members)
        name = f"{'Local Control' if control else group.kind} {index}"
        x0, y0, x1, y1 = footprint_bounds(
            footprint(graph.nodes[n]["kind"], seeds[n]) for n in members
        )
        regions[name] = (x0-2, y0-3, x1+2, y1+3)
        region_of.update(dict.fromkeys(members, name))
    core = (min(r[0] for r in regions.values()), min(r[1] for r in regions.values()),
            max(r[2] for r in regions.values()), max(r[3] for r in regions.values())) if regions else (0, 0, 0, 0)
    locked = set(decoder_nodes)

    def lock(item):
        if (item.kind in {"carry_chain", "repeat", "register_bank"}
                or item.kind in {"mux_tree", "parallel_slice", "barrel_shifter"}
                and item.hints.get("source") == "compiler_provenance"):
            locked.update(item.nodes)
        for child in item.children:
            lock(child)

    lock(recognition.root)
    io = [port_order(graph.nodes, kind) for kind in ("cc_input", "cc_output")]
    gaps = tuple(max(5, len(nodes) * 2 + config.layout.pin_clearance + 2) for nodes in io)
    ports = {}
    for side, (kind, nodes) in enumerate(zip(("cc_input", "cc_output"), io, strict=True)):
        x = core[0]-gaps[0]-3 if side == 0 else core[2]+gaps[1]+3
        rows = []
        for node in nodes:
            relatives = ([pin.node for pin in recognition.nets[node].sinks]
                         if side == 0 and node in recognition.nets
                         else graph.nodes[node]["inputs"])
            ys = [seeds[other][1] for other in relatives if other in seeds]
            preferred = round(median(ys)) if ys else (core[1]+core[3])//2
            rows.append(max(preferred, rows[-1]+8) if rows else preferred)
        # Anchor outlying IO rows within the available vertical window
        # while preserving declaration order and distinct 8-cell IO slots.
        from .tc_workshop import CANVASES
        side_length = CANVASES[config.canvas_target][1]
        if rows and rows[-1] - min(core[1], rows[0]) + 3 > side_length:
            last = min(core[1], rows[0]) + side_length - 3
            for i in reversed(range(len(rows))):
                rows[i] = min(rows[i], last)
                last = rows[i] - 8
        for node, row in zip(nodes, rows, strict=True):
            ports[node] = x, row
            region_of[node] = kind
    return SchematicFloorplan(seeds, ports, region_of, regions, core, gaps, pitch,
                              frozenset(locked), frozenset(recognition.datapath))


def widen_schematic_channel(plan, positions, nets, failed_nets):
    """Insert tracks at one congested seam, translating intact regions on its right."""
    regions = tuple(plan.regions.values())
    cuts = {x1+1 for _, _, x1, _ in regions if x1 < plan.core[2]}
    cuts = [cut for cut in cuts if all(not (x0 < cut <= x1) for x0, _, x1, _ in regions)]
    demand = Counter()
    for net_id in failed_nets:
        net = nets[net_id]
        source = positions[net.id][0]
        for sink in net.sinks:
            lo, hi = sorted((source, positions[sink.node][0]))
            for cut in cuts:
                if lo < cut < hi:
                    demand[cut] += 1
    if not demand:
        return None
    cut = max(demand, key=lambda c: (demand[c], c))
    width = 2 + min(10, 2*demand[cut])

    def move_x(x):
        return x + width if x >= cut else x

    def move(point):
        return move_x(point[0]), point[1]

    def move_box(box):
        return move_x(box[0]), box[1], move_x(box[2]), box[3]

    tracks = {}
    for net, track in plan.tracks.items():
        tracks[net] = (replace(track, coordinate=move_x(track.coordinate)) if track.vertical
                       else replace(track, start=move_x(track.start), end=move_x(track.end)))
    widened = replace(
        plan, seeds={node: move(p) for node, p in plan.seeds.items()},
        ports={node: move(p) for node, p in plan.ports.items()},
        regions={name: move_box(box) for name, box in plan.regions.items()},
        core=move_box(plan.core), tracks=tracks,
    )
    return widened, move, {"column": cut, "added_tracks": width, "demand": demand[cut]}
