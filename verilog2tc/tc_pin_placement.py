"""Shared topology pin placement with transactional local routing."""

from dataclasses import dataclass
import heapq

from .tc_geometry import GeometryError, check_geometry, layout_footprint as footprint
from .tc_layout_invariants import pin_escape
from .tc_layout_config import LayoutConfig
from .tc_primitives import wire_inputs
from .tc_topology import analyze_nets


DIRECTIONS = ((1, 0), (-1, 0), (0, 1), (0, -1))


@dataclass(frozen=True)
class PinCandidate:
    position: tuple[int, int]
    rotation: int
    strategy: str
    anchor_pins: tuple[tuple[int, int, int, int], ...] = ()


@dataclass
class CandidateResult:
    state: "PlacementState"
    candidate: PinCandidate
    cost: float
    new_wire_length: int
    new_bends: int
    trial_routed: bool = True


def _cells(points):
    cells = set()
    for a, b in zip(points, points[1:]):
        dx = (b[0] > a[0]) - (b[0] < a[0])
        dy = (b[1] > a[1]) - (b[1] < a[1])
        cells.update((a[0]+step*dx, a[1]+step*dy)
                     for step in range(abs(b[0]-a[0]) + abs(b[1]-a[1]) + 1))
    return cells


def _path_cost(points):
    length = sum(abs(b[0]-a[0]) + abs(b[1]-a[1])
                 for a, b in zip(points, points[1:]))
    return length, max(0, len(points)-2)


class PlacementState:
    """Copyable placement and routing state; transactions operate on a clone."""

    def __init__(self, graph, config: LayoutConfig | None = None, *,
                 nets=None, positions=None, rotations=None, wires=None, decisions=None, plan=None):
        self.graph = graph
        self.plan = plan
        self.config = config or LayoutConfig()
        self.nets = nets or analyze_nets(graph)
        self.positions = dict(positions or {})
        self.rotations = dict(rotations or {})
        self.wires = list(wires or [])
        self.decisions = list(decisions or [])
        self._body_cells = set()
        self._pin_cells = set()
        self._rebuild_occupancy()

    def _rebuild_occupancy(self):
        self._body_cells = set()
        self._pin_cells = set()
        self._escapes = set()
        self._wire_cells = set().union(*(_cells(w["points"]) for w in self.wires))
        for node, position in self.positions.items():
            rotation = self.rotations.get(node, 0)
            shape = footprint(self.graph.nodes[node]["kind"], position, rotation)
            if self._body_cells & set(shape.body):
                raise AssertionError(f"Component footprint collision at node {node}")
            self._body_cells.update(shape.body)
            pins = set(shape.inputs) | ({shape.output} if shape.output else set())
            if self._pin_cells & pins or pins & self._body_cells - set(shape.body):
                raise AssertionError(f"Component pin collision at node {node}")
            self._pin_cells.update(pins)
            if self.plan:
                self._escapes.update(pin_escape(self.graph.nodes[node]["kind"], shape, rotation))

    def clone(self):
        return PlacementState(
            self.graph, self.config, nets=self.nets,
            positions=self.positions, rotations=self.rotations,
            wires=self.wires, decisions=self.decisions, plan=self.plan,
        )

    def snapshot(self):
        return (
            tuple(sorted(self.positions.items())),
            tuple(sorted(self.rotations.items())),
            tuple(tuple(tuple(point) for point in wire["points"]) for wire in self.wires),
        )

    def load(self, other):
        self.positions = dict(other.positions)
        self.rotations = dict(other.rotations)
        self.wires = list(other.wires)
        self.decisions = list(other.decisions)
        self._rebuild_occupancy()

    def can_place(self, node, position, rotation):
        if node in self.positions or (rotation and not self.config.placement.allow_rotations):
            return False
        shape = footprint(self.graph.nodes[node]["kind"], position, rotation)
        pins = set(shape.inputs) | ({shape.output} if shape.output else set())
        if self.plan:
            if not self.plan.allows(node, position, shape, rotation):
                return False
            cells = set(shape.body) | pins
            escape = pin_escape(self.graph.nodes[node]["kind"], shape, rotation)
            if (cells & (self._wire_cells | self._escapes) or
                    escape & (self._body_cells | self._pin_cells) or
                    any(track.contains(point) for track in self.plan.tracks.values()
                        for point in cells | escape)):
                return False
        return not (
            self._body_cells & set(shape.body)
            or self._pin_cells & set(shape.body)
            or pins & self._body_cells
            or pins & self._pin_cells
        )

    def commit_place(self, node, position, rotation=0):
        if not self.can_place(node, position, rotation):
            return False
        self.positions[node] = tuple(position)
        self.rotations[node] = rotation
        shape = footprint(self.graph.nodes[node]["kind"], position, rotation)
        self._body_cells.update(shape.body)
        if self.plan:
            self._escapes.update(pin_escape(self.graph.nodes[node]["kind"], shape, rotation))
        self._pin_cells.update(shape.inputs)
        if shape.output is not None:
            self._pin_cells.add(shape.output)
        return True

    def begin_transaction(self):
        return PlacementTransaction(self)


class PlacementTransaction:
    def __init__(self, parent):
        self.parent = parent
        self.state = parent.clone()
        self.hard_failure = False

    def place(self, node, position, rotation):
        return self.state.commit_place(node, position, rotation)

    def route_incident(self, node):
        previous = list(self.state.wires)
        deferred = False
        self.hard_failure = False
        for net in sorted(self.state.nets.values(), key=lambda item: (-item.width, item.id)):
            if net.id not in self.state.positions:
                continue
            if self.state.plan and net.id in self.state.plan.tracks:
                # A reserved spine is not an actual connection yet. Keep the
                # candidate conservative until detailed routing has committed it.
                deferred = True
                continue
            for sink in net.sinks:
                if sink.node not in self.state.positions or node not in (sink.node, net.id):
                    continue
                if self.state.plan:
                    a, b = self.state.positions[net.id], self.state.positions[sink.node]
                    if abs(a[0]-b[0])+abs(a[1]-b[1]) > 2*self.state.plan.pitch:
                        continue
                path = self._route_pair(net.id, sink.node, sink.index)
                if path is None:
                    self.state.wires = previous
                    self.hard_failure = True
                    return False
                self.state.wires.append({
                    "net_id": net.id, "start": path[0], "end": path[-1],
                    "points": path, "comment": "",
                    "color": 4 if net.width == 1 else 6 if net.width == 32 else 2,
                })
        if not self._validate():
            self.state.wires = previous
            self.hard_failure = True
            return False
        self.state._wire_cells = set().union(*(_cells(w["points"]) for w in self.state.wires))
        return not deferred

    def _route_pair(self, net, sink_node, sink_index):
        source_shape = footprint(
            self.state.graph.nodes[net]["kind"], self.state.positions[net],
            self.state.rotations.get(net, 0),
        )
        sink_shape = footprint(
            self.state.graph.nodes[sink_node]["kind"], self.state.positions[sink_node],
            self.state.rotations.get(sink_node, 0),
        )
        start, target = source_shape.output, sink_shape.inputs[sink_index]
        candidates = []
        if start[0] == target[0] or start[1] == target[1]:
            candidates.append([start, target])
        candidates.extend((
            [start, (target[0], start[1]), target],
            [start, (start[0], target[1]), target],
        ))
        if start[0] != target[0] and start[1] != target[1]:
            mid_x = (start[0]+target[0])//2
            mid_y = (start[1]+target[1])//2
            candidates.extend((
                [start, (mid_x, start[1]), (mid_x, target[1]), target],
                [start, (start[0], mid_y), (target[0], mid_y), target],
            ))
        for points in sorted(set(tuple(points) for points in candidates),
                             key=lambda value: _path_cost(list(value))):
            if self._route_legal(self.state.wires + [{
                "start": points[0], "end": points[-1], "points": list(points), "comment": "",
            }]):
                return list(points)
        return None if self.state.plan else self._astar(start, target)

    def _route_legal(self, wires):
        components = [
            {"kind": self.state.graph.nodes[node]["kind"], "pos": position,
             "rot": self.state.rotations.get(node, 0), "settings": []}
            for node, position in self.state.positions.items()
        ]
        try:
            check_geometry(components, wires, shapes=[
                footprint(c["kind"], c["pos"], c["rot"]) for c in components
            ])
        except GeometryError:
            return False
        return True

    def _astar(self, start, target):
        if not self.state.positions:
            return None
        xs = [x for x, _ in self.state._body_cells] + [start[0], target[0]]
        ys = [y for _, y in self.state._body_cells] + [start[1], target[1]]
        xmin, xmax = min(xs)-20, max(xs)+20
        ymin, ymax = min(ys)-20, max(ys)+20
        queue = [(abs(start[0]-target[0])+abs(start[1]-target[1]), 0, start, None)]
        best = {(start, -1): 0}
        previous = {}
        found = None
        while queue:
            _, cost, point, axis = heapq.heappop(queue)
            if point == target:
                found = point, axis
                break
            for direction in DIRECTIONS:
                nxt = point[0]+direction[0], point[1]+direction[1]
                if not (xmin <= nxt[0] <= xmax and ymin <= nxt[1] <= ymax):
                    continue
                if nxt in self.state._body_cells and nxt != target:
                    continue
                next_axis = 0 if direction[1] == 0 else 1
                state = (nxt, next_axis)
                new_cost = cost+1+(2 if axis is not None and axis != next_axis else 0)
                if new_cost < best.get(state, 1 << 60):
                    best[state] = new_cost
                    previous[state] = (point, axis)
                    heapq.heappush(queue, (new_cost+abs(nxt[0]-target[0])+abs(nxt[1]-target[1]),
                                           new_cost, nxt, next_axis))
        if found is None:
            return None
        path, state = [], found
        while state[0] != start:
            path.append(state[0])
            state = previous[state]
        path.append(start)
        path.reverse()
        corners = [path[0]]
        direction = None
        for current, following in zip(path, path[1:]):
            step = ((following[0] > current[0]) - (following[0] < current[0]),
                    (following[1] > current[1]) - (following[1] < current[1]))
            if direction is None:
                corners.append(following)
            elif step == direction:
                corners[-1] = following
            else:
                corners.append(following)
            direction = step
        return corners if self._route_legal(self.state.wires + [{
            "start": corners[0], "end": corners[-1], "points": corners, "comment": "",
        }]) else None

    def _validate(self):
        return self._route_legal(self.state.wires)

    def rollback(self):
        return None

    def commit(self):
        self.parent.load(self.state)
        return self.parent


def _incident_pins(state, node):
    entries = []
    node_info = state.graph.nodes[node]
    for pin_index, source in enumerate(wire_inputs(node_info)):
        if source in state.positions:
            source_shape = footprint(state.graph.nodes[source]["kind"],
                                     state.positions[source], state.rotations.get(source, 0))
            entries.append(("sink", source_shape.output, pin_index))
    net = state.nets.get(node)
    if net:
        for sink in net.sinks:
            if sink.node in state.positions:
                sink_shape = footprint(state.graph.nodes[sink.node]["kind"],
                                       state.positions[sink.node],
                                       state.rotations.get(sink.node, 0))
                entries.append(("source", sink_shape.inputs[sink.index], -1))
    return entries


def generate_pin_candidates(state, component):
    entries = _incident_pins(state, component)
    if not entries:
        return []
    kind = state.graph.nodes[component]["kind"]
    candidates = {}
    for role, pin, pin_index in entries:
        rotations = range(4) if state.config.placement.allow_rotations else (0,)
        for rotation in rotations:
            shape = footprint(kind, (0, 0), rotation)
            own_pins = (shape.inputs[pin_index] if role == "sink" else shape.output)
            if isinstance(own_pins, tuple):
                own_pins = (own_pins,)
            for own_pin in own_pins:
                for dx, dy in DIRECTIONS:
                    gaps = (1, 2, 3, 4) if state.config.placement.gap_search else (1,)
                    for gap in gaps:
                        target = pin[0]+dx*gap, pin[1]+dy*gap
                        position = target[0]-own_pin[0], target[1]-own_pin[1]
                        if not state.can_place(component, position, rotation):
                            continue
                        strategy = ("pin_horizontal" if dx else "pin_vertical")
                        if gap > 1:
                            strategy += f"_gap{gap}"
                        item = PinCandidate(tuple(position), rotation, strategy,
                                            ((pin[0], pin[1], own_pin[0], own_pin[1]),))
                        candidates[(position[0], position[1], rotation, strategy)] = item
    connected = []
    for candidate in candidates.values():
        shape = footprint(kind, candidate.position, candidate.rotation)
        hits = 0
        for role, pin, pin_index in entries:
            if role == "sink":
                own = shape.inputs[pin_index]
            else:
                own = shape.output
            distance = abs(own[0]-pin[0])+abs(own[1]-pin[1])
            if ((own[0] == pin[0] or own[1] == pin[1])
                    and 1 <= distance <= 4):
                hits += 1
        if hits or not state.config.placement.pin_alignment:
            connected.append((hits, candidate))
    connected.sort(key=lambda item: (-item[0], item[1].strategy, item[1].rotation,
                                     item[1].position))
    return [
        candidate for _, candidate in connected[:state.config.placement.candidate_limit]
    ]


def evaluate_candidate(state, component, candidate):
    transaction = state.begin_transaction()
    if not transaction.place(component, candidate.position, candidate.rotation):
        return None
    trial_routed = transaction.route_incident(component)
    new_wires = transaction.state.wires[len(state.wires):]
    if transaction.hard_failure:
        return None
    if not trial_routed:
        incident = [
            pin for pin in state.graph.nodes[component]["inputs"]
            if pin in state.positions
        ]
        return CandidateResult(
            transaction.state, candidate, 100 + 8*len(incident), 0, 0,
            trial_routed=False,
        )
    if not new_wires:
        return CandidateResult(
            transaction.state, candidate, 25, 0, 0, trial_routed=True,
        )
    length = sum(_path_cost(wire["points"])[0] for wire in new_wires)
    bends = sum(_path_cost(wire["points"])[1] for wire in new_wires)
    return CandidateResult(
        transaction.state, candidate, length + 16*bends,
        length, bends, True,
    )
