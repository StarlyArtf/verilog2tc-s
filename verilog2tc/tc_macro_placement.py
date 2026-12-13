"""Bounded, pin-driven alternatives using existing initial geometry."""

from dataclasses import dataclass

from .tc_affinity_placement import _alternatives
from .tc_geometry import GeometryError, footprint, transform
from .tc_macro_plan import _weighted_median
from .tc_physical_macro import Transform, net_partition


@dataclass(frozen=True)
class MacroProposal:
    id: str
    scope: str
    positions: dict
    rotations: dict
    internal: frozenset
    preserved_routes: tuple = ()


def _pin(pin, positions, rotations):
    return transform(pin.offset, positions[pin.node], rotations.get(pin.node, 0))


def _footprint_cells(graph, positions, rotations, subset):
    for node in subset:
        shape = footprint(graph.nodes[node]["kind"], positions[node], rotations.get(node, 0))
        yield shape.body | set(shape.inputs + shape.outputs)


def _space_available(graph, positions, rotations, moved, occupied):
    for cells in _footprint_cells(graph, positions, rotations, sorted(moved)):
        if cells & occupied:
            return False
        occupied = occupied | cells
    return True


def _cost(nets, positions, rotations, members):
    local = exterior = 0
    for net in nets:
        terminals = (net.driver, *net.sinks)
        points = [_pin(pin, positions, rotations) for pin in terminals]
        xs, ys = zip(*points)
        span = max(xs) - min(xs) + max(ys) - min(ys)
        if all(pin.node in members for pin in terminals):
            local += span
        elif net.role not in {"CLOCK", "RESET"}:
            exterior += span / len(net.sinks)
    return local, exterior


def _strong_options(graph, macro, nets, positions, rotations):
    sources = {"attach", "strong"}
    if macro.kind not in sources:
        return
    for net in nets:
        if len({pin.node for pin in net.sinks}) != 1 or not all(
            pin.node in macro.leaves for pin in (net.driver, *net.sinks)
        ):
            continue
        node = net.driver.node
        for x, y, rotation in _alternatives(graph, net, node, positions, rotations):
            yield (positions | {node: (x, y)}, rotations | {node: rotation}, {node})


def _poses_for_region(macro, positions, rotations, nets, level):
    children = (macro.children if macro.kind in {"connected_region", "hierarchy_region"}
                else (macro,))
    for child in children:
        if not child.children:
            continue
        by_axis = ([], [])
        boundary = [net for net in nets if 0 < sum(
            pin.node in child.leaves for pin in (net.driver, *net.sinks)
        ) < 1 + len(net.sinks)]
        for net in boundary:
            if net.high_fanout or net.role in {"CLOCK", "RESET"}:
                continue
            inner = [pin for pin in (net.driver, *net.sinks) if pin.node in child.leaves]
            outer = [pin for pin in (net.driver, *net.sinks) if pin.node not in child.leaves]
            for a in inner:
                for b in outer:
                    src = _pin(a, positions, rotations)
                    dst = _pin(b, positions, rotations)
                    for axis in (0, 1):
                        delta = dst[axis] - src[axis]
                        by_axis[axis].append((delta, 1 / len(net.sinks)))
        dx, dy = (_weighted_median(axis) or 0 for axis in by_axis)
        dx, dy = (max(-6, min(6, value)) for value in (dx, dy))
        offsets = ((dx, 0), (0, dy), (dx, dy), (-2, 0), (0, -2), (0, 2))
        if level >= 5:
            offsets = ((*offsets, (2, 0), (0, -1), (0, 1)))
        for offset in dict.fromkeys(offsets):
            if offset == (0, 0):
                continue
            pose = Transform(offset)
            yield (positions | {node: pose.point(positions[node]) for node in child.leaves},
                   rotations, child.leaves)
        if level >= 4 and child.kind in {"functional", "fork_join", "hierarchy_region"}:
            anchor = positions[min(child.leaves)]
            for rotation in (1, 3):
                x, y = Transform(rotation=rotation).point(anchor)
                pose = Transform((anchor[0] - x, anchor[1] - y), rotation)
                yield (positions | {node: pose.point(positions[node]) for node in child.leaves},
                       rotations | {node: (rotations.get(node, 0) + rotation) % 4
                                    for node in child.leaves}, child.leaves)


def pin_driven_proposals(graph, tree, nets, positions, rotations, level, *, wires=(), limit=4):
    """Rank a bounded number of real geometric alternatives, with stable ties."""
    candidates = []

    def visit(macro):
        for child in macro.children:
            if child.children:
                visit(child)
        if macro.kind in {"attach", "strong"}:
            moves = _strong_options(graph, macro, nets.values(), positions, rotations)
        elif (macro.kind in {"connected_region", "hierarchy_region"} and level >= 3 or macro.kind in {
            "register_bank", "carry_chain", "repeat", "mux_tree", "chain", "fork_join", "fanout", "functional",
        }):
            moves = _poses_for_region(macro, positions, rotations, nets.values(), level)
        else:
            return
        relevant = [net for net in nets.values()
                    if any(pin.node in macro.leaves for pin in (net.driver, *net.sinks))]
        internal = frozenset(net.id for net in relevant if all(
            pin.node in macro.leaves for pin in (net.driver, *net.sinks)
        ))
        original = _cost(relevant, positions, rotations, macro.leaves)
        ranked = []
        occupied_by_movers = {}
        seen = set()
        for order, (updated, oriented, moved) in enumerate(moves):
            key = tuple((node, updated[node], oriented.get(node, 0)) for node in sorted(moved))
            if key in seen or all(positions[node] == point and rotations.get(node, 0) == angle
                                  for node, point, angle in key):
                continue
            seen.add(key)
            try:
                cells_key = frozenset(moved)
                if cells_key not in occupied_by_movers:
                    occupied_by_movers[cells_key] = set().union(*_footprint_cells(
                        graph, positions, rotations, positions.keys() - cells_key,
                    ))
                occupied = occupied_by_movers[cells_key]
                if not _space_available(graph, updated, oriented, moved, occupied):
                    continue
                score = _cost(relevant, updated, oriented, macro.leaves)
            except GeometryError:
                continue
            if macro.kind in {"attach", "strong"}:
                if score[0] >= original[0]:
                    continue
            elif sum(score) >= sum(original):
                continue
            ranked.append((score, order, updated, oriented, moved))
        for score, order, updated, oriented, moved in sorted(ranked, key=lambda entry: entry[:2])[:2]:
            rank = (0 if macro.kind == "strong" and "lowering_provenance_affinity" in macro.evidence else
                    1 if macro.kind == "connected_region" else 2)
            preserved = []
            for child in (macro.children if macro.kind == "connected_region" else (macro,)):
                if not child.children or macro.kind in {"attach", "strong"}:
                    continue
                node = min(child.leaves)
                rotation = (oriented.get(node, 0) - rotations.get(node, 0)) % 4
                x, y = Transform(rotation=rotation).point(positions[node])
                pose = Transform((updated[node][0] - x, updated[node][1] - y), rotation)
                child_nets, _ = net_partition(child, nets)
                for wire in wires:
                    if wire["net_id"] in child_nets:
                        line = tuple(pose.point(point) for point in wire["points"])
                        preserved.append({**wire, "points": line, "start": line[0], "end": line[-1]})
            candidates.append((rank, -abs(original[0] - score[0]), score, MacroProposal(
                f"{macro.id}:variant:{order}", macro.id, updated, oriented, internal, tuple(preserved),
            )))

    visit(tree)
    ordered = sorted(candidates, key=lambda item: (*item[:3], item[3].id))
    if level < 4:
        unique = {}
        for *_, candidate in ordered:
            unique.setdefault(candidate.scope, candidate)
        return tuple(unique.values())[:limit]
    return tuple(item[-1] for item in ordered[:limit])
