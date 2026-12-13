"""Physical occupancy and connected terminal evidence for TC macro variants."""

from collections import defaultdict
from dataclasses import dataclass

from .tc_geometry import check_geometry, footprint, transform
from .tc_primitives import DECODER_PIN
from .tc_topology import analyze_nets


DIRECTIONS = ((1, 0), (0, 1), (-1, 0), (0, -1))


@dataclass(frozen=True)
class PhysicalPinAccess:
    node: int
    index: int
    net_id: int
    point: tuple[int, int]
    preferred: tuple[int, int]
    available: tuple[tuple[int, int], ...]
    committed: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class PhysicalGeometryContract:
    body_occupancy: frozenset
    pin_occupancy: frozenset
    pin_access: tuple[PhysicalPinAccess, ...]
    committed_routes: tuple
    reserved_geometry: tuple
    track_capacity: tuple
    hard_constraints: tuple = ()
    ownership: tuple = ()


def wire_edges(wires):
    """Unit edges retain Net ID, even at an unconnected crossing."""
    for wire in wires:
        net = wire["net_id"]
        for (x, y), (u, v) in zip(wire["points"], wire["points"][1:]):
            dx, dy = (u > x) - (u < x), (v > y) - (v < y)
            for step in range(abs(u - x) + abs(v - y)):
                point = x + dx * step, y + dy * step
                yield net, point, (point[0] + dx, point[1] + dy)


def capture_geometry(graph, positions, rotations, wires, nets=None, *,
                     reserved=(), constraints=(), ownership=()):
    nodes = graph.nodes
    components = [
        {"kind": nodes[node]["kind"], "pos": point, "rot": rotations.get(node, 0)}
        for node, point in sorted(positions.items()) if nodes[node]["kind"] != DECODER_PIN
    ]
    geometry = check_geometry(components, wires, allow_diagonal=True)
    body = frozenset(cell for shape in geometry.footprints for cell in shape.body)
    pins = frozenset(cell for shape in geometry.footprints for cell in (*shape.inputs, *shape.outputs))
    connected = defaultdict(set)
    tracks = defaultdict(set)
    for net, start, end in wire_edges(wires):
        connected[net, start].add(end)
        connected[net, end].add(start)
        for point in (start, end):
            tracks[point, int(start[0] == end[0])].add(net)
    reservations = tuple(reserved)
    for point, axis, net in reservations:
        tracks[point, axis].add(net)
    accesses = []
    for net in (nets if nets is not None else analyze_nets(graph)).values():
        for pin in (net.driver, *net.sinks):
            if pin.node not in positions:
                continue
            kind = nodes[pin.node]["kind"]
            rotation = rotations.get(pin.node, 0)
            point = transform(pin.offset, positions[pin.node], rotation)
            heading = pin.heading
            if kind.startswith("switch_") and pin.index == 0:
                heading = (0, 1)
            elif kind == "decoder_3" and pin.index == 1:
                heading = (0, -1)
            preferred = transform(heading, point, rotation)
            committed = connected[net.id, point]
            available = []
            for dx, dy in DIRECTIONS:
                neighbor = point[0] + dx, point[1] + dy
                if neighbor not in body and neighbor not in pins and not (
                    tracks.get((neighbor, int(dx == 0)), set()) - {net.id}
                ):
                    available.append(neighbor)
            accesses.append(PhysicalPinAccess(
                pin.node, pin.index, net.id, point, preferred,
                tuple(sorted(set(available) | committed)), tuple(sorted(committed)),
            ))
    return PhysicalGeometryContract(
        body, pins, tuple(accesses),
        tuple((wire["net_id"], tuple(wire["points"])) for wire in wires),
        reservations, tuple((point, axis, tuple(sorted(ids)))
                            for (point, axis), ids in sorted(tracks.items())),
        tuple(constraints), tuple(ownership),
    )


def pin_diagnostics(contract, candidate, scope):
    claims = defaultdict(list)
    issues = []
    for pin in contract.pin_access:
        if pin.preferred in contract.body_occupancy or pin.preferred in contract.pin_occupancy:
            reason = "PIN_BODY_BLOCKED" if pin.preferred in contract.body_occupancy else "PIN_ESCAPE_CONFLICT"
            issues.append((reason, pin, pin.preferred))
        elif not pin.committed:
            axis = int(pin.preferred[0] == pin.point[0])
            claims[pin.preferred, axis].append(pin)
        if not pin.available:
            issues.append(("PIN_ACCESS_UNAVAILABLE", pin, pin.preferred))
    for (point, _), pins in claims.items():
        if len({pin.net_id for pin in pins}) > 1:
            issues.extend(("PIN_ESCAPE_CONFLICT", pin, point) for pin in pins)
    return [{
        "code": reason, "candidate": candidate, "scope": scope, "component": pin.node,
        "pin": pin.index, "net_id": pin.net_id, "point": pin.point, "conflict_point": point,
        "alternative_escape": bool(set(pin.available) - {point}),
        "joint_route_confirmed": bool(pin.committed), "phase": "pin_access",
        "budget_exhausted": False, "rolled_back": False,
    } for reason, pin, point in issues]
