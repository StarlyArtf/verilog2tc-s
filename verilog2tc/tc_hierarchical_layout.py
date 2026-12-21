"""Route verified TC-IR ports onto native multi-pin component instances."""

from dataclasses import dataclass, replace
from collections import defaultdict
import heapq
import math
from statistics import median

from .tc_binary import (
    build_custom_component_header, build_nets, parse_circuit_bytes,
    serialize_circuit_v16,
)
from .tc_architecture import test_device
from .tc_workshop import center, check_canvas
from .tc_geometry import PROTECTED_BODIES, Footprint, Point, auxiliary_pins, check_geometry, external_offset, footprint
from .tc_layout_config import LayoutConfig
from .tc_layout_invariants import PORT_KINDS, check_port_boundaries, footprint_bounds, port_order
from .tc_route import route_and_emit
from .tc_search_budget import budget_entry, checkpoint, timed
from .tc_semantic_metrics import measure, semantic_cost
from .tc_primitives import DECODER_PIN, DECODER_PINS, wire_inputs


@dataclass(frozen=True)
class Port:
    name: str
    direction: str
    width: int
    offset: Point


@dataclass(frozen=True)
class Chip:
    id: int
    ports: tuple[Port, ...]
    body: frozenset[Point] | None = None


@dataclass(frozen=True)
class Instance:
    name: str
    chip: Chip
    proxies: dict[str, str]
    permanent_id: int


def _rectangle(x, y, left, right, top, bottom):
    return frozenset((x + i, y + j) for i in range(left, right + 1) for j in range(top, bottom + 1))


def _shape(component: dict, chips: dict[int, Chip]) -> Footprint:
    kind = component["kind"]
    x, y = component["pos"]
    if kind == "custom":
        ports = chips[component["custom_id"]].ports
        ins = tuple((x + p.offset[0], y + p.offset[1]) for p in ports if p.direction == "input")
        outs = tuple((x + p.offset[0], y + p.offset[1]) for p in ports if p.direction == "output")
        if chips[component["custom_id"]].body is not None:
            body = frozenset((x+dx, y+dy) for dx, dy in chips[component["custom_id"]].body)
            return Footprint(body, ins, outs[0] if outs else None, outs[1:])
        ys = [v-y for _, v in (*ins, *outs)]
        inner_left = max((u-x+1 for u, _ in ins), default=-7)
        inner_right = min((u-x-1 for u, _ in outs), default=7)
        body = _rectangle(x, y, inner_left, inner_right, min(ys, default=0)-1, max(ys, default=0)+1)
        return Footprint(body, ins, outs[0] if outs else None, outs[1:])
    return footprint(kind, component["pos"], component.get("rot", 0))


def _routing_shapes(components, shapes, pass_through):
    """Retain custom outlines, public ports, and electrical keepouts in PCL-ex."""
    if not pass_through:
        return shapes
    return [
        shape if component["kind"] in PROTECTED_BODIES else replace(
            shape, body=auxiliary_pins(component["kind"], component["pos"], component["rot"]),
        )
        for component, shape in zip(components, shapes, strict=True)
    ]


@dataclass(frozen=True)
class BridgePlan:
    name: str
    custom_positions: tuple[tuple[str, Point], ...]
    external_positions: tuple[tuple[int, Point], ...]
    proxy_cost: int = 0
    interleave: bool = False


def _component_points(shape):
    return (*shape.body, *shape.inputs, *shape.outputs)


def _old_pin(component, shape):
    return shape.output if component["kind"] == "cc_input" else shape.inputs[0]


def _offset_point(point, offset):
    return point[0] + offset[0], point[1] + offset[1]


def _interface_plans(
    instances, chips, original, flat_wires, by_label, inputs, outputs, architecture,
):
    """Generate macro and port placements from real proxy coordinates."""
    proxy_ids = {
        by_label[label] for instance in instances for label in instance.proxies.values()
    }
    external_ids = set(inputs) | set(outputs)
    core_ids = [
        node for node in range(len(original))
        if node not in proxy_ids and node not in external_ids
    ]
    gap = 5
    core_cells = set()
    core_x, core_y = [], []
    for node in core_ids:
        shape = _shape(original[node], {})
        points = _component_points(shape)
        core_cells.update(points)
        core_x.extend(point[0] for point in points)
        core_y.extend(point[1] for point in points)
    for wire in flat_wires:
        for a, b in zip(wire["points"], wire["points"][1:]):
            dx = (b[0] > a[0]) - (b[0] < a[0])
            dy = (b[1] > a[1]) - (b[1] < a[1])
            for step in range(abs(b[0] - a[0]) + abs(b[1] - a[1]) + 1):
                point = a[0] + step * dx, a[1] + step * dy
                core_cells.add(point)
                core_x.append(point[0])
                core_y.append(point[1])
    if not core_x:
        return ()
    left, right = min(core_x), max(core_x)
    top, bottom = min(core_y), max(core_y)
    target_by_port = {}
    desired = {}
    shapes = {}
    instance_by_name = {instance.name: instance for instance in instances}
    for instance in instances:
        shapes[instance.name] = _shape({
            "kind": "custom", "pos": (0, 0), "rot": 0,
            "custom_id": instance.chip.id,
        }, chips)
        ideals = []
        for port in instance.chip.ports:
            node = by_label[instance.proxies[port.name]]
            target = _old_pin(original[node], _shape(original[node], {}))
            target_by_port[instance.name, port.name] = target
            ideals.append((
                target[0] - port.offset[0],
                target[1] - port.offset[1],
            ))
        desired[instance.name] = (
            round(median(point[0] for point in ideals)),
            round(median(point[1] for point in ideals)),
        )

    def connections(instance, anchor):
        return sum(
            abs(anchor[0] + port.offset[0] - target_by_port[instance.name, port.name][0])
            + abs(anchor[1] + port.offset[1] - target_by_port[instance.name, port.name][1])
            for port in instance.chip.ports
        )

    def macro_position(instance, side, occupied):
        shape = shapes[instance.name]
        cells = shape.body or _component_points(shape) or ((0, 0),)
        x0, x1 = min(point[0] for point in cells), max(point[0] for point in cells)
        y0, y1 = min(point[1] for point in cells), max(point[1] for point in cells)
        dx, dy = desired[instance.name]
        if side == "hole":
            dx, dy = desired[instance.name]
            choices = []
            for radius in range(0, 129, 4):
                deltas = [(0, 0)] if radius == 0 else [
                    (x, radius - abs(x))
                    for x in range(-radius, radius + 1, 4)
                ]
                for ox, oy in deltas:
                    for sy in ((1,) if oy == 0 else (1, -1)):
                        point = dx + ox, dy + oy * sy
                        trial = _shape({
                            "kind": "custom", "pos": point, "rot": 0,
                            "custom_id": instance.chip.id,
                        }, chips)
                        cells = set(_component_points(trial))
                        if not cells & occupied:
                            choices.append((connections(instance, point), point, cells))
                if choices:
                    break
            return min(choices, default=None)
        if side == "top":
            base, limits, axis = (dx, top - gap - y1), (left, right), 0
        elif side == "bottom":
            base, limits, axis = (dx, bottom + gap - y0), (left, right), 0
        elif side == "left":
            base, limits, axis = (left - gap - x1, dy), (top, bottom), 1
        else:
            base, limits, axis = (right + gap - x0, dy), (top, bottom), 1
        offsets = [0]
        for delta in range(4, limits[1] - limits[0] + 5, 4):
            offsets.extend((delta, -delta))
        choices = []
        for delta in offsets:
            point = list(base)
            point[axis] = min(limits[1], max(limits[0], point[axis] + delta))
            point = tuple(point)
            trial = _shape({
                "kind": "custom", "pos": point, "rot": 0,
                "custom_id": instance.chip.id,
            }, chips)
            cells = set(_component_points(trial))
            if cells & occupied:
                continue
            choices.append((connections(instance, point), point, cells))
        return min(choices, default=None)

    def build(name, side_for, *, interleave=False):
        occupied = set(core_cells)
        custom = {}
        for instance in sorted(
            instances,
            key=lambda item: (
                -len(item.chip.ports), desired[item.name], item.name,
            ),
        ):
            choice = macro_position(instance, side_for(instance), occupied)
            if choice is None:
                return None
            _, point, cells = choice
            custom[instance.name] = point
            occupied.update(cells)
        all_points = list(occupied)
        current_left = min(point[0] for point in all_points)
        current_right = max(point[0] for point in all_points)
        external = {}
        for node in sorted((*inputs, *outputs)):
            source = original[node]
            target = _old_pin(source, _shape(source, {}))
            component = test_device(source.copy(), keep_pin=False) if architecture else source.copy()
            trial = _shape({**component, "pos": (0, 0)}, chips)
            pin = (
                trial.output
                if component["kind"] in {"push_button", "constant", "cc_input"}
                else trial.inputs[0]
            )
            side = "left" if target[0] <= (left + right) // 2 else "right"
            body_x = [point[0] for point in trial.body]
            x = (
                current_left - gap - max(body_x)
                if side == "left" else current_right + gap - min(body_x)
            )
            y = target[1] - pin[1]
            choice = None
            for delta in [0, *(
                value for distance in range(4, bottom - top + 9, 4)
                for value in (distance, -distance)
            )]:
                point = x, y + delta
                actual = _shape({**component, "pos": point}, chips)
                cells = set(_component_points(actual))
                if not cells & occupied:
                    choice = point, cells
                    break
            if choice is None:
                return None
            point, cells = choice
            external[node] = point
            occupied.update(cells)
        proxy_cost = sum(
            connections(instance_by_name[name], point)
            for name, point in custom.items()
        )
        for node, point in external.items():
            target = _old_pin(original[node], _shape(original[node], {}))
            proxy_cost += abs(point[0] - target[0]) + abs(point[1] - target[1])
        return BridgePlan(
            name, tuple(sorted(custom.items())), tuple(sorted(external.items())),
            proxy_cost, interleave,
        )

    center_x = (left + right) / 2
    center_y = (top + bottom) / 2

    def nearest_side(instance):
        dx, dy = desired[instance.name]
        if abs(dx - center_x) >= abs(dy - center_y):
            return "left" if dx < center_x else "right"
        return "top" if dy < center_y else "bottom"

    plans = []
    signatures = set()
    for name, side in (
        ("nearest-hole", lambda instance: "hole"),
        ("top-band", lambda instance: "top"),
        ("bottom-band", lambda instance: "bottom"),
        ("peripheral-nearest", nearest_side),
        ("left-right-split",
         lambda instance: "left"
         if desired[instance.name][0] < center_x else "right"),
    ):
        plan = build(name, side, interleave=name == "nearest-hole")
        signature = (plan.custom_positions, plan.external_positions) if plan else None
        if plan is not None and signature not in signatures:
            signatures.add(signature)
            plans.append(plan)
    return tuple(plans)


def _compact_empty_strips(components, wires, chips):
    """Remove fully empty post-bridge rows/columns without changing topology."""
    for axis in (0, 1):
        while True:
            shapes = [_shape(component, chips) for component in components]
            occupied = {
                point[axis] for shape in shapes for point in _component_points(shape)
            }
            for wire in wires:
                for a, b in zip(wire["points"], wire["points"][1:]):
                    dx = (b[0] > a[0]) - (b[0] < a[0])
                    dy = (b[1] > a[1]) - (b[1] < a[1])
                    for step in range(abs(b[0] - a[0]) + abs(b[1] - a[1]) + 1):
                        occupied.add((a[0] + step * dx, a[1] + step * dy)[axis])
            ordered = sorted(occupied)
            gap = next((
                (a + 1, b - 1, b - a - 1)
                for a, b in zip(ordered, ordered[1:]) if b - a > 1
            ), None)
            if gap is None:
                break
            _, end, amount = gap

            def move(point):
                result = list(point)
                if result[axis] > end:
                    result[axis] -= amount
                return tuple(result)

            components[:] = [
                {**component, "pos": move(component["pos"])}
                for component in components
            ]
            wires[:] = [
                {**wire,
                 "points": [move(point) for point in wire["points"]],
                 "start": move(wire["start"]), "end": move(wire["end"])}
                for wire in wires
            ]


def _split_wire_at_points(wire, points):
    """Split one known net's wire at its intended bridge contacts."""
    targets = set(points)
    if not targets:
        return [wire]
    result = []
    for a, b in zip(wire["points"], wire["points"][1:]):
        splits = sorted({
            point for point in targets
            if (point == a or point == b or (
                a[0] == b[0] == point[0]
                and min(a[1], b[1]) < point[1] < max(a[1], b[1])
            ) or (
                a[1] == b[1] == point[1]
                and min(a[0], b[0]) < point[0] < max(a[0], b[0])
            ))
        }, key=lambda point: (
            abs(point[0] - a[0]) + abs(point[1] - a[1])
        ))
        sequence = [a, *(point for point in splits if point != a), b]
        for start, end in zip(sequence, sequence[1:]):
            if start != end:
                result.append({
                    **wire, "start": start, "end": end,
                    "points": [start, end],
                })
    if len(wire["points"]) == 1:
        result.append(wire)
    return result


def _route_bridge_path(start, target, blocked, wire_cells, wire_axes, wire_degree,
                       horizontal_edges, vertical_edges, unsafe):
    xs = [point[0] for point in blocked] + [start[0], target[0]]
    ys = [point[1] for point in blocked] + [start[1], target[1]]
    xmin, xmax = min(xs) - 20, max(xs) + 20
    ymin, ymax = min(ys) - 20, max(ys) + 20
    initial = (start[0], start[1], -1)
    queue = [(
        abs(start[0] - target[0]) + abs(start[1] - target[1]), 0, initial,
    )]
    best = {initial: 0}
    previous = {}
    while queue:
        _, cost, state = heapq.heappop(queue)
        if cost != best.get(state):
            continue
        x, y, axis = state
        if (x, y) == target:
            path = [(x, y)]
            while state in previous:
                state = previous[state]
                path.append((state[0], state[1]))
            path.reverse()
            corners = [path[0]]
            direction = None
            for current, following in zip(path, path[1:]):
                step = (
                    (following[0] > current[0]) - (following[0] < current[0]),
                    (following[1] > current[1]) - (following[1] < current[1]),
                )
                if direction is None:
                    corners.append(following)
                elif step == direction:
                    corners[-1] = following
                else:
                    corners.append(following)
                direction = step
            return corners
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            point = x + dx, y + dy
            if not (xmin <= point[0] <= xmax and ymin <= point[1] <= ymax):
                continue
            if point != target and point in blocked:
                continue
            axis2 = 0 if dy == 0 else 1
            edge = frozenset(((x, y), point))
            if point != target and point in unsafe:
                continue
            if edge in (horizontal_edges if axis2 == 0 else vertical_edges):
                continue
            if (x, y) in wire_cells and (
                axis2 in wire_axes[x, y]
                or (axis >= 0 and axis2 != axis)
            ):
                continue
            bend = 2 if axis >= 0 and axis2 != axis else 0
            nxt = point[0], point[1], axis2
            new_cost = cost + 1 + bend
            if new_cost >= best.get(nxt, 1 << 60):
                continue
            best[nxt] = new_cost
            previous[nxt] = state
            heapq.heappush(queue, (
                new_cost + abs(point[0] - target[0]) + abs(point[1] - target[1]),
                new_cost, nxt,
            ))
    return None


def _has_combinational_cycle(components, shapes, wires):
    """Stateful/custom boundaries break dependency; native gate loops are illegal."""
    stateful = {
        "register_word", "register_bit", "counter", "sram", "ram",
        "custom", "cc_input", "cc_output", "push_button",
        "probe_wire_bit", "probe_wire_word",
    }
    point_net = {}
    for net_index, net in enumerate(build_nets(wires)):
        for point in net["endpoints"]:
            point_net[tuple(point)] = net_index
    drivers = defaultdict(set)
    for index, (component, shape) in enumerate(zip(components, shapes, strict=True)):
        if component["kind"] in stateful:
            continue
        for point in shape.outputs:
            net = point_net.get(tuple(point))
            if net is not None:
                drivers[net].add(index)
    edges = defaultdict(set)
    active = set()
    indegree = defaultdict(int)
    for sink, (component, shape) in enumerate(zip(components, shapes, strict=True)):
        if component["kind"] in stateful:
            continue
        for point in shape.inputs:
            net = point_net.get(tuple(point))
            for source in drivers.get(net, ()):
                if source == sink:
                    return True
                edges[source].add(sink)
                active.update((source, sink))
                indegree[sink] += 1
    queue = [node for node in active if indegree[node] == 0]
    visited = 0
    while queue:
        node = queue.pop()
        visited += 1
        for sink in edges[node]:
            indegree[sink] -= 1
            if indegree[sink] == 0:
                queue.append(sink)
    return visited != len(active)


def _hierarchy_pads(graph, components, shapes, physical_nodes, instances, child_index, by_label):
    pads = {}
    for node, physical in physical_nodes.items():
        shape = shapes[physical]
        pads[node] = (shape.inputs, None if graph.nodes[node]["kind"] in DECODER_PINS else shape.output)
    for n in graph.nodes:
        if n["kind"] == DECODER_PIN:
            owner = shapes[physical_nodes[n["inputs"][0]]]
            pads[n["id"]] = ((), owner.outputs[n["settings"][0]])
    for instance in instances:
        c = components[child_index[instance.name]]
        if c["kind"] != "custom" or c["custom_id"] != instance.chip.id:
            raise AssertionError(f"Hierarchy LVS: wrong custom definition for {instance.name}")
        x,y = c["pos"]
        for port in instance.chip.ports:
            dx,dy = port.offset
            point = x+dx,y+dy
            node = by_label[instance.proxies[port.name]]
            pads[node] = ((), point) if port.direction == "output" else ((point,), None)
    return pads


def _annotate_hierarchy(graph, components, wires, chips, physical_nodes, instances, child_index, by_label):
    from .tc_wire_comments import annotate_wires

    shapes = [_shape(c, chips) for c in components]
    pads = _hierarchy_pads(graph, components, shapes, physical_nodes, instances, child_index, by_label)
    drivers = {pin: node for node, (_, pin) in pads.items() if pin is not None}
    names = {by_label[proxy]: f"{instance.name}.{port}"
             for instance in instances for port, proxy in instance.proxies.items()}
    annotate_wires(graph, wires, drivers, names)


def _check_hierarchy_lvs(graph, components, shapes, geometry, physical_nodes, instances, child_index, by_label):
    point_net = {p: i for i, n in enumerate(geometry.nets) for p in n["endpoints"]}
    pads = _hierarchy_pads(graph, components, shapes, physical_nodes, instances, child_index, by_label)
    drivers = {}
    for node, (_, pin) in pads.items():
        net = point_net.get(pin)
        if net is not None:
            if net in drivers:
                raise AssertionError(f"Hierarchy LVS: drivers {drivers[net]} and {node} share a net")
            drivers[net] = node
    used = set()
    for n in graph.nodes:
        for pin, source in zip(pads[n["id"]][0], wire_inputs(n), strict=True):
            net = point_net.get(pin)
            if drivers.get(net) != source:
                raise AssertionError(f"Hierarchy LVS: component {n['id']} pin {pin} expected driver {source}")
            used.add(net)
    if used != set(range(len(geometry.nets))):
        raise AssertionError("Hierarchy LVS: wire without an expected load")
    return pads


def _build_bridge_plan(
    plan, graph, instances, chips, original, flat_wires, by_label, inputs, outputs,
    architecture, custom_id, description, canvas_target, *, pass_through=False, wire_comments=False,
    pins=None, preserve=False,
):
    """Materialize and fully route one interface-plan candidate."""
    components = []
    attachments = {}
    physical_nodes = {}
    child_index = {}
    custom = dict(plan.custom_positions)
    instance_by_name = {instance.name: instance for instance in instances}
    for instance in instances:
        point = custom[instance.name]
        index = len(components)
        child_index[instance.name] = index
        components.append(dict(
            kind="custom", pos=point, rot=0, permanent_id=instance.permanent_id,
            user_label=instance.name, custom_string="", settings=[],
            buffer_size=0, ui_order=0, word_size=8, is_immutable=False,
            gate_variant=-1, delay_variant=0, is_little_endian=True,
            init_data="zeroes", linked_components=[], selected_programs={},
            custom_id=instance.chip.id, custom_explicit_word_sizes={},
        ))
        shape = _shape(components[index], chips)
        for port in instance.chip.ports:
            node = by_label[instance_by_name[instance.name].proxies[port.name]]
            attachments[node] = _offset_point(point, port.offset)
    external = dict(plan.external_positions)
    for node, point in external.items():
        component = original[node].copy()
        if architecture:
            component = test_device(component, keep_pin=False)
        component["pos"] = point
        physical_nodes[node] = len(components)
        components.append(component)
        shape = _shape(component, chips)
        attachments[node] = shape.output if original[node]["kind"] == "cc_input" else shape.inputs[0]
    interface_shapes = [_shape(component, chips) for component in components]
    interface_points = [
        point for shape in interface_shapes for point in _component_points(shape)
    ]
    native_original_nodes = [
        node for node in range(len(original)) if node not in attachments
    ]
    native_original_shapes = [
        _shape(original[node], {}) for node in native_original_nodes
    ]
    native_points = [
        point for shape in native_original_shapes for point in _component_points(shape)
    ]
    dynamic_gap = 8 + math.ceil(math.sqrt(max(1, len(attachments))))
    lift = 0 if plan.interleave else (
        max(point[1] for point in interface_points)
        + dynamic_gap
        - min(point[1] for point in native_points)
        if interface_points and native_points else 0
    )

    def lift_point(point):
        return point[0], point[1] + lift

    for node, component in enumerate(original):
        if node not in attachments and component["kind"] != DECODER_PIN:
            physical_nodes[node] = len(components)
            components.append({**component, "pos": lift_point(component["pos"])})
    frame = None
    if pins:
        from .tc_pin_planner import PinPlan
        # The physical parent contains chips, not the temporary proxy terminals.
        # Derive the final envelope after the native deck has been lifted.
        public = set(external)
        indices = {physical_nodes[node] for node in public}
        points = [point for idx, c in enumerate(components) if idx not in indices
                  for point in _component_points(_shape(c, chips))]
        planner = PinPlan(graph, pins, preserve=preserve, public_ids=public)
        planner.place_around(external, points)
        frame = planner.frame(external)
        for node, point in external.items():
            c = components[physical_nodes[node]]
            c["pos"] = point
            attachments[node] = _old_pin(c, _shape(c, chips))
    shapes = [_shape(component, chips) for component in components]
    blocked = {
        point for shape in _routing_shapes(components, shapes, pass_through)
        for point in _component_points(shape)
    }
    wires = [
        {**wire,
         "points": [lift_point(tuple(point)) for point in wire["points"]],
         "start": lift_point(tuple(wire["start"])),
         "end": lift_point(tuple(wire["end"]))}
        for wire in flat_wires
    ]
    flat_wire_count = len(wires)
    flat_net_by_wire = {}
    for net_index, net in enumerate(build_nets(wires)):
        for wire in net["wires"]:
            flat_net_by_wire[id(wire)] = net_index
    point_net = {}
    for net_index, net in enumerate(build_nets(wires)):
        for point in net["endpoints"]:
            point_net[tuple(point)] = net_index
    wire_cells = set()
    horizontal_edges = set()
    vertical_edges = set()
    wire_axes = defaultdict(set)
    wire_degree = defaultdict(int)

    wire_ends = set()

    def add_route(points):
        wire_ends.update((points[0], points[-1]))
        for a, b in zip(points, points[1:]):
            dx = (b[0] > a[0]) - (b[0] < a[0])
            dy = (b[1] > a[1]) - (b[1] < a[1])
            axis = 0 if dy == 0 else 1
            edges = horizontal_edges if axis == 0 else vertical_edges
            for step in range(abs(b[0] - a[0]) + abs(b[1] - a[1]) + 1):
                point = a[0] + step * dx, a[1] + step * dy
                wire_cells.add(point)
                wire_axes[point].add(axis)
                if step < abs(b[0] - a[0]) + abs(b[1] - a[1]):
                    nxt = point[0] + dx, point[1] + dy
                    edges.add(frozenset((point, nxt)))
                    wire_degree[point] += 1
                    wire_degree[nxt] += 1

    for wire in wires:
        add_route(wire["points"])

    def unsafe_cells():
        return wire_ends | {
            point for point, axes in wire_axes.items()
            if len(axes) > 1 or wire_degree[point] != 2
        }

    targets_by_net = defaultdict(set)
    for node, component in enumerate(original):
        if node not in attachments:
            continue
        if component["kind"] == "decoder_pin":
            continue
        source = attachments[node]
        target = lift_point(_old_pin(component, _shape(component, {})))
        net_index = point_net.get(target)
        if net_index is None:
            if component["kind"] == "cc_input":
                continue
            return None, {"name": plan.name, "code": "UNWIRED_PROXY", "component": node}
        targets_by_net[net_index].add(target)
        if source == target:
            continue
        points = _route_bridge_path(
            source, target, blocked, wire_cells, wire_axes, wire_degree,
            horizontal_edges, vertical_edges, unsafe_cells(),
        )
        if points is None:
            return None, {
                "name": plan.name, "code": "BRIDGE_ROUTE_FAILED",
                "component": node, "label": component.get("user_label", ""),
                "source": source, "target": target,
            }
        add_route(points)
        wires.append({
            "start": points[0], "end": points[-1], "points": points,
            "color": 4 if component["word_size"] == 1
            else 6 if component["word_size"] == 32 else 2,
            "comment": "",
        })
    split_flat = []
    for wire in wires[:flat_wire_count]:
        targets = targets_by_net.get(flat_net_by_wire.get(id(wire)), ())
        split_flat.extend(_split_wire_at_points(wire, targets))
    wires = split_flat + wires[flat_wire_count:]
    raw_components = [dict(component) for component in components]
    raw_wires = [
        {**wire, "points": list(wire["points"])} for wire in wires
    ]
    if not frame:
        _compact_empty_strips(components, wires, chips)
    for wire in wires:
        points = [
            tuple(point) for index, point in enumerate(wire["points"])
            if index == 0 or tuple(point) != tuple(wire["points"][index - 1])
        ]
        wire.update(points=points, start=points[0], end=points[-1])
    components, wires, report = center(
        components, wires, shapes=[_shape(component, chips) for component in components],
        target=canvas_target, offset=frame.offset if frame else None,
    )
    if frame:
        frame.record(report)
    shapes = [_shape(component, chips) for component in components]
    header = build_custom_component_header(
        custom_id, description, sorted({instance.chip.id for instance in instances}),
    )
    if wire_comments:
        _annotate_hierarchy(graph, components, wires, chips, physical_nodes, instances, child_index, by_label)
    blob = serialize_circuit_v16(header, components, wires)
    actual = parse_circuit_bytes(blob, legacy_fallback=False)
    actual_shapes = [_shape(component, chips) for component in actual["components"]]
    invalid = next((
        {"index": index, "start": wire.get("start"), "end": wire.get("end"),
         "points": wire.get("points")}
        for index, wire in enumerate(actual["wires"])
        if len(wire.get("points", ())) < 2
        or (wire.get("start"), wire.get("end"))
        != (tuple(wire["points"][0]), tuple(wire["points"][-1]))
    ), None)
    if invalid is not None:
        return None, {
            "name": plan.name, "code": "INVALID_SERIALIZED_WIRE", **invalid,
        }
    def verify_bridge(actual, actual_shapes):
        if actual["dependencies"] != sorted(chips):
            raise AssertionError("Hierarchy serialization changed custom dependencies")
        geometry = check_geometry(
            actual["components"], actual["wires"],
            shapes=_routing_shapes(actual["components"], actual_shapes, pass_through),
        )
        check_canvas(
            actual["components"], actual["wires"], shapes=actual_shapes,
            target=canvas_target,
        )
        if canvas_target == "foundry":
            from .tc_pin_map import check_pin_access
            report["pin_access"] = check_pin_access(actual["components"], actual_shapes)
            if pins:
                from .tc_pin_map import verify_slots
                verify_slots(blob, pins, report)
        if _has_combinational_cycle(
            actual["components"], actual_shapes, actual["wires"],
        ):
            raise ValueError("native combinational cycle after hierarchy bridge")
        _check_hierarchy_lvs(
            graph, actual["components"], actual_shapes, geometry, physical_nodes,
            instances, child_index, by_label,
        )
        return geometry

    compacted = frame is None
    try:
        geometry = verify_bridge(actual, actual_shapes)
    except (AssertionError, ValueError) as error:
        if frame:
            return None, {"name": plan.name, "code": "PIN_BRIDGE_FAILED", "error": str(error)}
        compacted = False
        components, wires = raw_components, raw_wires
        for wire in wires:
            points = [
                tuple(point) for index, point in enumerate(wire["points"])
                if index == 0 or tuple(point) != tuple(wire["points"][index - 1])
            ]
            wire.update(points=points, start=points[0], end=points[-1])
        components, wires, report = center(
            components, wires,
            shapes=[_shape(component, chips) for component in components],
            target=canvas_target,
        )
        header = build_custom_component_header(
            custom_id, description,
            sorted({instance.chip.id for instance in instances}),
        )
        if wire_comments:
            _annotate_hierarchy(graph, components, wires, chips, physical_nodes, instances, child_index, by_label)
        blob = serialize_circuit_v16(header, components, wires)
        actual = parse_circuit_bytes(blob, legacy_fallback=False)
        actual_shapes = [_shape(component, chips) for component in actual["components"]]
        try:
            geometry = verify_bridge(actual, actual_shapes)
        except (AssertionError, ValueError):
            return None, {
                "name": plan.name, "code": "BRIDGE_GEOMETRY_FAILED",
                "error": str(error),
            }
    occupied = {
        point for shape in actual_shapes for point in shape.body
    }
    route = set()
    for wire in actual["wires"]:
        for a, b in zip(wire["points"], wire["points"][1:]):
            dx = (b[0] > a[0]) - (b[0] < a[0])
            dy = (b[1] > a[1]) - (b[1] < a[1])
            route.update(
                (a[0] + step * dx, a[1] + step * dy)
                for step in range(abs(b[0] - a[0]) + abs(b[1] - a[1]) + 1)
            )
    dead = max(0, report["area"] - len(occupied) - len(route - occupied))
    score = (
        geometry.length * .035
        + geometry.crossings * 8
        + report["area"] * .08
        + dead * .22
    )
    return blob, {
        "name": plan.name,
        "code": "COMMITTED",
        "interleave": plan.interleave,
        "proxy_cost": plan.proxy_cost,
        "compacted": compacted,
        "score": score,
        "canvas": report,
        "area": report["area"],
        "width": report["width"],
        "height": report["height"],
        "wire_length": geometry.length,
        "wire_crossings": geometry.crossings,
        "dead_space": dead,
        "custom_positions": dict(plan.custom_positions),
        "external_positions": external,
    }


def prepare_module(graph, custom_id, description, config, target, layout_mode, pins=None):
    """Route the proxy netlist once, sharing its geometry with child-side selection."""
    debug = {}
    if any(n["kind"] in ("sram", "sram_bank") for n in graph.nodes):
        layout_mode = "pcl"
    blob, stats = route_and_emit(
        graph, custom_id=custom_id, description=description, verbose=False, layout=layout_mode,
        config=config, debug=debug, target=target, locked_pins=pins or None, pin_policy="partial",
    )
    return blob, stats, debug


@budget_entry
def render_module(
    graph, instances: list[Instance], custom_id: int, description: str, config: LayoutConfig,
    *, architecture: bool = False, layout_mode: str = "pcl", pins=None, prepared=None,
) -> tuple[bytes, dict]:
    """Lay out gates, then connect their boundary terminals to real chip pins."""
    if architecture and pins:
        raise ValueError("Architecture tops have no Foundry shell pins")
    if any(n["kind"] in ("sram", "sram_bank") for n in graph.nodes):
        layout_mode = "pcl"
    pass_through = layout_mode == "pcl-ex"
    canvas_target = "architecture" if architecture else "foundry"
    blob, layout_stats, layout_debug = prepared or prepare_module(
        graph, custom_id, description, config, canvas_target, layout_mode,
        pins if not instances else None)
    original = layout_debug.get("interface_board", layout_debug["logical_board"])["components"]
    flat_wires = layout_debug["board"]["wires"]
    metrics = layout_stats["layout_metrics"]
    # Reuse the verified layout. Rebuilding compressed slots here discards
    # pitch equality classes and changes the geometry of repeated slices.
    layout_info = {"layout": layout_stats["layout"]}
    if "local_portfolio" in layout_stats:
        layout_info["local_portfolio"] = layout_stats["local_portfolio"]
    by_label = {n["label"]: n["id"] for n in graph.nodes if n["kind"] in ("cc_input", "cc_output")}
    proxies = {by_label[label] for instance in instances for label in instance.proxies.values()}
    inputs, outputs = ([n for n in port_order(graph.nodes, kind) if n not in proxies]
                       for kind in ("cc_input", "cc_output"))
    if not architecture and max(len(inputs), len(outputs)) > 30:
        raise ValueError(f"{graph.name}: at most 30 physical ports per side")
    if not instances:
        offsets = {external_offset(original[n]["pos"]) for n in inputs+outputs}
        if architecture or len(offsets) == len(inputs)+len(outputs):
            layout_info.update({k: layout_stats[k] for k in ("canvas", "workshop", "width", "height", "area")
                                if k in layout_stats})
            layout_info.update({k: metrics[k] for k in ("wire_length", "wire_crossings", "semantic",
                                                         "semantic_score", "schematic") if k in metrics})
            return blob, layout_info
    layout_info["layout"] += "+bridge"
    chips = {instance.chip.id: instance.chip for instance in instances}
    plans = _interface_plans(
        instances, chips, original, flat_wires, by_label, inputs, outputs, architecture,
    )
    plans = sorted(plans, key=lambda plan: (plan.proxy_cost, plan.name))
    bridge_limit = {"fast": 1, "normal": 2, "thorough": len(plans)}[config.effort]
    routed_plans = []
    for predicate in (
        lambda plan: plan.name in {
            "nearest-hole", "peripheral-nearest", "left-right-split",
        },
        lambda plan: plan.name in {"top-band", "bottom-band"},
    ):
        chosen = next((plan for plan in plans if predicate(plan)), None)
        if chosen is not None and chosen not in routed_plans:
            routed_plans.append(chosen)
    routed_plans.extend(plan for plan in plans if plan not in routed_plans)
    candidates = []
    rejected = []
    routed_names = set()
    from .tc_pin_planner import movement_key
    elastic = any(s.get("mode", "horizontal") not in ("fixed", "auto") for s in (pins or {}).values())
    for preserve in ((True, False) if elastic else (False,)):
        for index, plan in enumerate(routed_plans):
            if index >= bridge_limit and (candidates or (not pins and not pass_through)):
                break
            routed_names.add(plan.name)
            checkpoint()
            try:
                candidate_blob, candidate = _build_bridge_plan(
                    plan, graph, instances, chips, original, flat_wires, by_label, inputs, outputs,
                    architecture, custom_id, description, canvas_target, pass_through=pass_through,
                    wire_comments=config.wire_comments,
                    pins=pins, preserve=preserve,
                )
            except (ValueError, AssertionError, RuntimeError) as error:
                if not pins:
                    raise
                rejected.append(dict(name=plan.name, code="PIN_PLACEMENT", error=str(error)))
                continue
            if candidate_blob is None:
                rejected.append(candidate)
            else:
                score = (*movement_key(candidate["canvas"]), candidate["score"])
                candidates.append((score, plan.name, candidate_blob, candidate))
        if candidates:
            break
    if pins and not candidates:
        raise ValueError(f"No legal hierarchical pin placement: {rejected}")
    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1]))
        _, selected, blob, bridge = candidates[0]
        layout_info.update(
            layout=layout_info["layout"] + ":" + selected,
            bridge={
                "algorithm": "macro-aware-interface-portfolio",
                "selected": selected,
                "plans": [
                    {"name": plan.name, "proxy_cost": plan.proxy_cost,
                     "fully_routed": plan.name in routed_names}
                    for index, plan in enumerate(plans)
                ],
                "candidates": [item[-1] for item in candidates],
                "rejected": rejected,
            },
            width=bridge["width"], height=bridge["height"], area=bridge["area"],
            wire_length=bridge["wire_length"], wire_crossings=bridge["wire_crossings"],
            canvas=bridge["canvas"],
            **{key: metrics[key] for key in (
                "semantic", "semantic_score", "schematic",
            ) if key in metrics},
            native_combinational_cycle=False,
        )
        return blob, layout_info
    layout_info["bridge"] = {
        "algorithm": "macro-aware-interface-portfolio",
        "selected": None,
        "plan_count": len(plans),
        "plans": [
            {"name": plan.name, "proxy_cost": plan.proxy_cost,
             "fully_routed": plan.name in routed_names}
            for index, plan in enumerate(plans)
        ],
        "rejected": rejected,
        "fallback": "legacy-interface-deck",
    }

    components = []
    attachments = {}
    native_nodes = {}
    external_index = {}
    child_index = {}

    # Each custom instance gets columns wide enough for distinct pin escape rails.
    child_x = 96
    child_y = 8 + 4 * max(len(inputs), len(outputs)) + 32
    for instance in instances:
        port_count = len(instance.chip.ports)
        outline = _shape({"kind": "custom", "custom_id": instance.chip.id, "pos": (0, 0)}, chips)
        extra = max((abs(x) for x, _ in _component_points(outline)), default=8)
        child_x += port_count + extra + 6
        component = dict(
            kind="custom", pos=(child_x, child_y), rot=0, permanent_id=instance.permanent_id,
            user_label=instance.name, custom_string="", settings=[], buffer_size=0,
            ui_order=0, word_size=8, is_immutable=False, gate_variant=-1, delay_variant=0,
            is_little_endian=True, init_data="zeroes", linked_components=[],
            selected_programs={}, custom_id=instance.chip.id, custom_explicit_word_sizes={},
        )
        child_index[instance.name] = len(components)
        components.append(component)
        for port in instance.chip.ports:
            dx, dy = port.offset
            x, y = child_x + dx, child_y + dy
            attachments[by_label[instance.proxies[port.name]]] = (x, y)
        child_x += port_count + extra + 6

    # Foundry pin coordinates determine the public offsets in the parent board.
    left_x = -64
    right_x = max(64, child_x + 48) if architecture else 64
    native = (_shape(c, {}) for c in original if c["kind"] not in PORT_KINDS)
    instance_shapes = [_shape(c, chips) for c in components]
    span = footprint_bounds((*native, *instance_shapes))
    if span:
        # Leave enough space for individual external escape rails. Keep ports
        # on the engine's eight-cell attachment lattice.
        left_x = min(-64, 8*((span[0]-8-2*len(inputs))//8))
        right_x = max(64, 8*((span[2]+15+2*len(outputs))//8))
    for direction, nodes, x in (("input", inputs, left_x), ("output", outputs, right_x)):
        for i, node in enumerate(nodes):
            c = original[node].copy()
            c["pos"] = (x, 8 * (i - len(nodes)//2))
            if architecture:
                c = test_device(c, keep_pin=False)
            external_index[node] = len(components)
            components.append(c)
            shape = _shape(c, chips)
            point = shape.output if direction == "input" else shape.inputs[0]
            attachments[node] = point

    top_shapes = [_shape(c, chips) for c in components]
    interface_points = [p for shape in top_shapes for p in (*shape.body, *shape.inputs, *shape.outputs)]
    deck_y = max((y for _,y in interface_points), default=0) + 10
    old_shapes = [_shape(c, {}) for c in original]
    inner_points = [p for shape in old_shapes for p in (*shape.body, *shape.inputs, *shape.outputs)]
    inner_points.extend(p for record in flat_wires for p in record["points"])
    lift = deck_y + 2*len(attachments) + 12 - min((y for _,y in inner_points), default=0)
    def move(point):
        return point[0], point[1] + lift

    def record(points, color):
        return dict(start=points[0], end=points[-1], points=points, color=color, comment="")

    wires = [record([move(p) for p in w["points"]], w["color"]) for w in flat_wires]
    moved_parts = [{**component, "pos": move(component["pos"])} for component in original]
    moved_shapes = [_shape(component, {}) for component in moved_parts]
    route_shapes = [*top_shapes, *_routing_shapes(moved_parts, moved_shapes, pass_through)]
    blocked = {p for shape in route_shapes for p in shape.body}
    blocked.update(p for shape in route_shapes for p in (*shape.inputs, *shape.outputs))
    wire_cells, horizontal_edges, vertical_edges = set(), set(), set()
    wire_axes = defaultdict(set)
    wire_degree = defaultdict(int)

    def add_wire_edges(points):
        for a, b in zip(points, points[1:]):
            dx = (b[0] > a[0]) - (b[0] < a[0])
            dy = (b[1] > a[1]) - (b[1] < a[1])
            axis = 0 if dy == 0 else 1
            edges = horizontal_edges if axis == 0 else vertical_edges
            for step in range(abs(b[0]-a[0]) + abs(b[1]-a[1])):
                first = a[0] + step*dx, a[1] + step*dy
                second = first[0] + dx, first[1] + dy
                edges.add(frozenset((first, second)))
                wire_cells.update((first, second))
                wire_axes[first].add(axis)
                wire_axes[second].add(axis)
                wire_degree[first] += 1
                wire_degree[second] += 1

    for wire in wires:
        add_wire_edges(wire["points"])
    unsafe_wire_cells = {
        point for point, axes in wire_axes.items()
        if len(axes) > 1 or wire_degree[point] != 2
    }

    @timed("routing")
    def route_bridge(start, target, blockers):
        xs = [p[0] for p in blocked] + [start[0], target[0]]
        ys = [p[1] for p in blocked] + [start[1], target[1]]
        xmin, xmax = min(xs)-20, max(xs)+20
        ymin, ymax = min(ys)-20, max(ys)+20

        def heuristic(point):
            return abs(point[0]-target[0]) + abs(point[1]-target[1])

        initial = (start[0], start[1], -1)
        queue = [(heuristic(start), 0, initial)]
        best = {initial: 0}
        previous = {}
        while queue:
            checkpoint()
            _, cost, state = heapq.heappop(queue)
            if cost != best.get(state):
                continue
            x, y, axis = state
            if (x, y) == target:
                path = [(x, y)]
                while state in previous:
                    state = previous[state]
                    path.append((state[0], state[1]))
                path.reverse()
                path = [point for index, point in enumerate(path)
                        if index == 0 or point != path[index-1]]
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
                return corners
            for dx, dy in ((1,0),(-1,0),(0,1),(0,-1)):
                point = x+dx, y+dy
                if not (xmin <= point[0] <= xmax and ymin <= point[1] <= ymax):
                    continue
                if point != target and point in blockers:
                    continue
                if point != target and point in unsafe_wire_cells:
                    continue
                next_axis = 0 if dy == 0 else 1
                if frozenset(((x,y), point)) in (
                        horizontal_edges if next_axis == 0 else vertical_edges):
                    continue
                if (x, y) in wire_cells and axis >= 0 and (
                        next_axis != axis or next_axis in wire_axes[x, y]):
                    continue
                bend = 2 if axis >= 0 and next_axis != axis else 0
                state2 = (point[0], point[1], next_axis)
                new_cost = cost + 1 + bend
                if new_cost < best.get(state2, 1 << 60):
                    best[state2] = new_cost
                    previous[state2] = state
                    heapq.heappush(queue, (new_cost+heuristic(point), new_cost, state2))
        return None
    occupied_ends = {p for w in flat_wires for p in (w["start"], w["end"])}
    for node, c in enumerate(original):
        if c["kind"] == DECODER_PIN:
            continue
        shape = old_shapes[node]
        if node not in attachments:
            native_nodes[node] = len(components)
            components.append({**c, "pos": move(c["pos"])})
            continue
        a = attachments[node]
        is_driver = c["kind"] == "cc_input"
        old_pin = shape.output if is_driver else shape.inputs[0]
        if old_pin not in occupied_ends:
            if is_driver:
                continue
            raise AssertionError(f"Unwired load {c['user_label']}")
        x, y = a
        target = move(old_pin)
        points = route_bridge((x,y), target, blocked)
        if points is None:
            raise ValueError(f"Cannot connect hierarchical pin {c['user_label']} at {(x,y)} to {target}")
        add_wire_edges(points)
        unsafe_wire_cells = {
            point for point, axes in wire_axes.items()
            if len(axes) > 1 or wire_degree[point] != 2
        }
        # Emit explicit corners the same way as the existing router.
        for start, end in zip(points, points[1:]):
            wires.append(record([start,end], 4 if c["word_size"] == 1 else 6 if c["word_size"] == 32 else 2))

    dependencies = sorted(chips)
    header = build_custom_component_header(custom_id, description, dependencies)
    components, wires, report = center(
        components, wires, shapes=[_shape(c, chips) for c in components], target=canvas_target,
    )
    layout_info.update(canvas=report, width=report["width"], height=report["height"], area=report["area"])
    if not architecture:
        layout_info["workshop"] = report
    if config.wire_comments:
        _annotate_hierarchy(graph, components, wires, chips, native_nodes | external_index, instances, child_index, by_label)
    blob = serialize_circuit_v16(header, components, wires)
    actual = parse_circuit_bytes(blob, legacy_fallback=False)
    if any(n["kind"] in ("sram", "sram_bank") for n in graph.nodes):
        from .tc_ram import decode_ram
        actual = decode_ram(actual, shapes=[_shape(c, chips) for c in actual["components"]])
    if actual["dependencies"] != dependencies or actual["components"] != components:
        raise AssertionError("Hierarchy serialization changed component records or dependencies")
    decoded_components = actual["components"]
    shapes = [_shape(c, chips) for c in decoded_components]
    geometry = check_geometry(
        decoded_components, actual["wires"],
        shapes=_routing_shapes(decoded_components, shapes, pass_through),
    )
    check_canvas(decoded_components, actual["wires"], shapes=shapes, target=canvas_target)
    if not architecture:
        from .tc_pin_map import check_pin_access
        report["pin_access"] = check_pin_access(decoded_components, shapes)
        check_port_boundaries(decoded_components, shapes)
    pads = _check_hierarchy_lvs(
        graph, decoded_components, shapes, geometry, native_nodes | external_index,
        instances, child_index, by_label,
    )
    # Project the physical child pads back to their proxy node IDs. Bodies
    # count once per child, even when it has multiple boundary pins.
    logical = []
    logical_shapes = []
    physical = native_nodes | external_index
    for node in range(len(graph.nodes)):
        ins, out = pads[node]
        if node in physical:
            index = physical[node]
            pos, body = decoded_components[index]["pos"], shapes[index].body
        else:
            pos, body = out if out is not None else ins[0], frozenset()
        logical.append({"pos": pos})
        logical_shapes.append(Footprint(body, ins, out))
    logical_shapes.extend(Footprint(shapes[i].body, (), None) for i in child_index.values())
    semantic = measure(layout_debug["recognition"], {"components": logical},
                       replace(geometry, footprints=logical_shapes))
    if semantic["mandatory_invariant_failures"]:
        raise ValueError("Hierarchy readback violates mandatory structure geometry")
    if _has_combinational_cycle(decoded_components, shapes, actual["wires"]):
        raise ValueError("native combinational cycle after hierarchy bridge")
    layout_info.update(semantic=semantic, semantic_score=semantic_cost(semantic),
                       wire_length=geometry.length, wire_crossings=geometry.crossings,
                       native_combinational_cycle=False)
    return blob, layout_info
