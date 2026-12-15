"""Measurable geometry invariants for recognized layout structures."""

from dataclasses import dataclass


@dataclass(frozen=True)
class InvariantResult:
    structure_id: str
    kind: str
    name: str
    mandatory: bool
    passed: bool
    value: float | None
    reason: str = ""


def _shape(slots, nodes):
    base_x, base_y = slots[nodes[0]]
    return tuple((slots[node][0]-base_x, slots[node][1]-base_y) for node in nodes)


def _shape_error(slots, groups):
    reference = _shape(slots, groups[0])
    return sum(
        sum(abs(a[0]-b[0]) + abs(a[1]-b[1]) for a, b in zip(reference, _shape(slots, group)))
        for group in groups[1:]
    )


def ordered_axis(points):
    """A local row/column can grow in either sense, without bit inversions."""
    for axis in (0, 1):
        deltas = [b[axis]-a[axis] for a, b in zip(points, points[1:])]
        if deltas and (min(deltas) > 0 or max(deltas) < 0):
            return axis, 1 if deltas[0] > 0 else -1
    return None


def check_invariants(graph, recognition, slots) -> list[InvariantResult]:
    """Return mandatory and preferred structure checks on final component anchors."""
    checks = []
    selected_ids = set()

    def collect(item):
        selected_ids.add(item.id)
        for child in item.children:
            collect(child)

    collect(recognition.root)
    for item in recognition.structures:
        if item.id not in selected_ids:
            continue
        if not all(node in slots for node in item.nodes):
            continue
        if item.kind == "carry_chain":
            groups = [tuple(group) for group in item.hints.get("slices", ())]
            if len(groups) > 1:
                error = _shape_error(slots, groups)
                checks.append(InvariantResult(
                    item.id, item.kind, "equal_slice_geometry", True, error == 0, error,
                    "carry slices must share normalized component offsets",
                ))
                monotonic = ordered_axis([slots[group[-1]] for group in groups]) is not None
                checks.append(InvariantResult(
                    item.id, item.kind, "carry_order", True, monotonic, None,
                    "carry slices must preserve real bit order",
                ))
            elif chunks := item.hints.get("compiler_chunks"):
                # Lowered words can differ in width and internal geometry.
                # Compare corresponding chunk origins in verified bit order.
                checks.append(InvariantResult(
                    item.id, item.kind, "carry_order", True,
                    ordered_axis([slots[chunk[0]] for chunk in chunks]) is not None, None,
                    "lowered carry chunks must retain logical order",
                ))
        elif item.kind == "repeat":
            groups = [tuple(group) for group in item.hints.get("instances", ())]
            if len(groups) > 1:
                error = _shape_error(slots, groups)
                checks.append(InvariantResult(
                    item.id, item.kind, "equal_instance_geometry", True, error == 0, error,
                    "verified repeated regions must share normalized offsets",
                ))
        elif item.kind == "register_bank" and len(item.nodes) > 1:
            positions = [slots[node] for node in item.nodes]
            pitches = [(b[0]-a[0], b[1]-a[1]) for a, b in zip(positions, positions[1:])]
            passed = len(set(pitches)) == 1 and pitches[0] != (0, 0)
            checks.append(InvariantResult(
                item.id, item.kind, "uniform_pitch", True, passed, float(len(set(pitches))),
                "register bank must preserve order and equal pitch",
            ))
        elif item.kind == "chain" and len(item.nodes) > 1:
            # Dependency order comes from the netlist. Straightness is a
            # preference for ordinary chains. A folded path is still legal.
            axes = item.hints.get("local_axes")
            if axes:
                passed = all((slots[b][0]-slots[a][0])*dx + (slots[b][1]-slots[a][1])*dy > 0
                             for a, b, (dx, dy) in zip(item.nodes[:-1], item.nodes[1:], axes, strict=True))
                checks.append(InvariantResult(
                    item.id, item.kind, "local_sequence", True, passed, None,
                    "maintain the chosen variant's per-link growth directions",
                ))
            passed = ordered_axis([slots[n] for n in item.nodes]) is not None
            checks.append(InvariantResult(
                item.id, item.kind, "forward_sequence", False, passed, None,
                "prefer consistent growth along a local axis",
            ))
        elif item.kind == "mux_tree":
            root = item.hints.get("root")
            leaves = [node for node in item.nodes if node != root]
            passed = root in slots and all(slots[root][0] > slots[node][0] for node in leaves)
            checks.append(InvariantResult(
                item.id, item.kind, "root_to_the_right", False, passed, None,
                "prefer a rightward MUX tree",
            ))
        elif item.kind == "attach":
            auxiliary, anchor = item.nodes
            distance = abs(slots[auxiliary][0]-slots[anchor][0]) + abs(slots[auxiliary][1]-slots[anchor][1])
            checks.append(InvariantResult(
                item.id, item.kind, "local_attachment", False, distance <= 3, float(distance),
                "auxiliary logic should remain local to its owner",
            ))
    return checks


def spacing_conflicts(graph, recognition, slots):
    """Only reject failures invariant under monotone row/column expansion."""
    def direction(a, b):
        return tuple((y > x) - (y < x) for x, y in zip(slots[a], slots[b]))

    structures = {item.id: item for item in recognition.structures}
    for failure in mandatory_failures(check_invariants(graph, recognition, slots)):
        item = structures[failure.structure_id]
        if failure.name == "uniform_pitch":
            steps = {direction(a, b) for a, b in zip(item.nodes, item.nodes[1:])}
            if len(steps) > 1 or (0, 0) in steps:
                yield failure
        elif failure.name in {"equal_slice_geometry", "equal_instance_geometry"}:
            key = "slices" if item.kind == "carry_chain" else "instances"
            shapes = {tuple(direction(group[0], n) for n in group)
                      for group in item.hints[key]}
            if len(shapes) > 1:
                yield failure
        elif failure.name == "carry_order":
            yield failure
        elif failure.name == "local_sequence":
            if all(dx == 0 or dy == 0 for dx, dy in item.hints["local_axes"]):
                yield failure


def mandatory_failures(checks) -> list[InvariantResult]:
    return [check for check in checks if check.mandatory and not check.passed]


PORT_KINDS = {"cc_input", "cc_output"}


def footprint_bounds(shapes):
    points = [point for shape in shapes for point in (*shape.body, *shape.inputs, *shape.outputs)]
    if not points:
        return None
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def port_order(components, kind):
    """Keep declaration groups together and order split buses by logical index."""
    import re

    groups = {}
    for node, component in enumerate(components):
        if component["kind"] != kind:
            continue
        label = component.get("label", component.get("user_label", ""))
        match = re.fullmatch(r"(.*?)(?:\[([0-9]+)\]|([0-9]+))", label)
        if match:
            key = ("bus", match[1])
            index = int(match[2] or match[3])
        else:
            key = ("port", node)
            index = 0
        groups.setdefault(key, []).append((index, node))
    return [node for group in groups.values() for _, node in sorted(group)]


def check_port_boundaries(components, shapes, *, gaps=(2, 2)):
    """Validate real pin and body extents, including the final decoded board."""
    core = footprint_bounds(shape for c, shape in zip(components, shapes, strict=True)
                            if c["kind"] not in PORT_KINDS)
    from .tc_pin_map import pin_plan
    interface = pin_plan()
    if interface and interface.extended:
        from .tc_pin_constraints import side_of
        for i, s in interface.specs.items():
            side = side_of(s)
            if not core or not side:
                continue
            x0, y0, x1, y1 = footprint_bounds((shapes[i],))
            gap = gaps[int(s["direction"] == "output")]
            clearance = {"left": core[0]-x1, "top": core[1]-y1,
                         "right": x0-core[2], "bottom": y0-core[3]}
            if clearance[side] < gap:
                raise ValueError(f"Port {i} intrudes into the {side} access channel")
        return
    input_edge, output_edge = None, None
    for kind, gap in zip(("cc_input", "cc_output"), gaps, strict=True):
        ports = port_order(components, kind)
        if not ports:
            continue
        positions = [components[n]["pos"] for n in ports]
        if any(components[n]["rot"] != 0 for n in ports):
            raise ValueError(f"{kind} must face into the left-to-right interface")
        if interface is None and (len({x for x, _ in positions}) != 1 or any(
            a[1] >= b[1] for a, b in zip(positions, positions[1:])
        )):
            raise ValueError(f"{kind} grouping or bus order violated")
        left, _, right, _ = footprint_bounds(shapes[n] for n in ports)
        if kind == "cc_input":
            input_edge = right
            if core and right > core[0] - gap:
                raise ValueError("Input footprint intrudes into its access channel")
        else:
            output_edge = left
            if core and left < core[2] + gap:
                raise ValueError("Output footprint intrudes into its access channel")
    if input_edge is not None and output_edge is not None and input_edge >= output_edge:
        raise ValueError("Input and output boundaries overlap")


def pin_escape(kind, shape, rotation):
    from .tc_geometry import transform

    offsets = [(-1, 0)] * len(shape.inputs)
    if kind.startswith("switch_"):
        offsets[0] = (0, 1)
    if kind == "decoder_3":
        offsets[1] = (0, -1)
    if shape.output is not None:
        offsets.append((1, 0))
    return {transform(offset, point, rotation) for offset, point in
            zip(offsets, (*shape.inputs, *shape.outputs), strict=True)}


def validate_schematic(graph, recognition, components, shapes, gaps, *, pin_contract=None):
    check_port_boundaries(components, shapes, gaps=gaps)
    positions = {i: c["pos"] for i, c in enumerate(components)}
    failures = mandatory_failures(check_invariants(graph, recognition, positions))
    if failures:
        raise ValueError("Constructive structure violation: " +
                         ", ".join(f"{f.structure_id}:{f.name}" for f in failures))
    blocked = set().union(*(set(s.body) | set(s.inputs) | set(s.outputs) for s in shapes))
    if pin_contract is not None:
        physical_pins = {point for shape in shapes for point in (*shape.inputs, *shape.outputs)}
        if (pin_contract.pin_occupancy != physical_pins
                or pin_contract.body_occupancy != {point for shape in shapes for point in shape.body}):
            raise ValueError("Pin access contract occupancy differs from schematic")
        from .tc_geometry import transform
        from .tc_topology import analyze_nets

        expected = {
            (pin.node, pin.index, net.id, transform(pin.offset, components[pin.node]["pos"],
                                                     components[pin.node]["rot"]))
            for net in analyze_nets(graph).values() for pin in (net.driver, *net.sinks)
        }
        supplied = {(pin.node, pin.index, pin.net_id, pin.point) for pin in pin_contract.pin_access}
        if expected != supplied or any(not pin.committed for pin in pin_contract.pin_access):
            raise ValueError("PIN_ACCESS_UNAVAILABLE")
        return
    for component, shape in zip(components, shapes, strict=True):
        if pin_escape(component["kind"], shape, component["rot"]) & blocked:
            raise ValueError(f"Blocked pin escape at {component['pos']}")
