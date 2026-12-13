"""Dynamic local spacing decisions derived from real topology and wires."""

from __future__ import annotations

from dataclasses import dataclass

from .tc_layout_config import GeometryOptions
from .tc_physical_rules import PhysicalRules
from .tc_topology import instance_path


@dataclass(frozen=True)
class LocalSpacingDecision:
    axis: int
    boundary: int
    minimum: int
    preferred: int
    actual: int
    demand: int
    reasons: tuple[str, ...]
    scope: str = "independent"
    scope_id: str | None = None
    owners: tuple[int, ...] = ()


class SpacingPlan:
    """Per-boundary mutable runtime spacing; never a global pitch table."""

    def __init__(
        self,
        geometry: GeometryOptions,
        rules: PhysicalRules | None = None,
    ):
        self.geometry = geometry
        self.rules = rules or PhysicalRules()
        self._minimum: dict[tuple[int, int], int] = {}
        self._preferred: dict[tuple[int, int], int] = {}
        self._actual: dict[tuple[int, int], int] = {}
        self._demand: dict[tuple[int, int], int] = {}
        self._reasons: dict[tuple[int, int], list[str]] = {}
        self._scope: dict[tuple[int, int], str] = {}
        self._scope_id: dict[tuple[int, int], str | None] = {}
        self._owners: dict[tuple[int, int], tuple[int, ...]] = {}
        self._columns: list[int] = []
        self._rows: list[int] = []

    def gap(self, axis: int, boundary: int) -> int:
        key = (axis, boundary)
        if key not in self._actual:
            raise KeyError(f"No spacing boundary for axis {axis}, index {boundary}")
        return self._actual[key]

    def seed_floorplan(self, graph, floorplan, topology, *, geometry_scopes=()) -> None:
        slots = floorplan.slots
        self._columns = sorted({x for x, _ in slots.values()})
        self._rows = sorted({y for _, y in slots.values()})
        self._minimum.clear()
        self._preferred.clear()
        self._actual.clear()
        self._demand.clear()
        self._reasons.clear()
        self._scope.clear()
        self._scope_id.clear()
        self._owners.clear()

        minimum = self.rules.minimum_component_gap(
            self.geometry.minimum_component_gap
        )
        preferred = max(
            minimum,
            self.rules.minimum_component_gap(
                self.geometry.preferred_component_gap
            ),
        )
        for axis, coordinates in ((0, self._columns), (1, self._rows)):
            modules = {value: set() for value in coordinates}
            for node, point in slots.items():
                path = instance_path(graph, node)
                if path:
                    modules[point[axis]].add(path[0])
            for boundary, (left, right) in enumerate(zip(coordinates, coordinates[1:])):
                key = axis, boundary
                lower = max(minimum, self.geometry.minimum_layer_gap) if axis == 0 else minimum
                if modules[left] and modules[right] and modules[left].isdisjoint(modules[right]):
                    lower = max(lower, self.geometry.minimum_module_gap)
                self._minimum[key] = lower
                self._preferred[key] = max(lower, preferred)
                self._actual[key] = self._preferred[key] if not self.geometry.adaptive_space else lower
                self._demand[key] = 0
                self._reasons[key] = []
                self._scope[key] = "independent"
                self._scope_id[key] = None
                self._owners[key] = ()

        group_sizes = {
            f"shared:" + "-".join(map(str, members)): len(members)
            for members in topology.groups
        }
        for net in topology.profiles.values():
            if not net.net.sinks:
                continue
            source = slots.get(net.net_id)
            sinks = [slots.get(pin.node) for pin in net.net.sinks]
            if source is None or any(sink is None for sink in sinks):
                continue
            crossing_axes = []
            if min(sink[0] for sink in sinks) > source[0]:
                crossing_axes.append((0, source[0], min(sink[0] for sink in sinks)))
            if max(sink[0] for sink in sinks) < source[0]:
                crossing_axes.append((0, source[0], max(sink[0] for sink in sinks)))
            if min(sink[1] for sink in sinks) != source[1] or max(sink[1] for sink in sinks) != source[1]:
                crossing_axes.append((
                    1,
                    min(source[1], *(sink[1] for sink in sinks)),
                    max(source[1], *(sink[1] for sink in sinks)),
                ))
            for axis, low, high in crossing_axes:
                for boundary in range(len(self._columns)-1 if axis == 0 else len(self._rows)-1):
                    coordinate = self._columns if axis == 0 else self._rows
                    if coordinate[boundary] < high and coordinate[boundary+1] > low:
                        key = axis, boundary
                        group = net.shared_group or f"net:{net.net_id}"
                        self._reasons[key].append(f"signal:{group}")
                        if self._reasons[key].count(f"signal:{group}") == 1:
                            self._demand[key] += group_sizes.get(
                                net.shared_group or "", 1
                            )

        for key in self._actual:
            self._update_actual(key)

        for scope in sorted(
            geometry_scopes,
            key=lambda item: (item.scope == "shared_pitch", item.id),
        ):
            if scope.scope == "shared_pitch":
                owned = tuple(scope.members)
                axis = 0 if len({slots[node][0] for node in owned}) > len(
                    {slots[node][1] for node in owned}
                ) else 1
                coordinates = sorted({slots[node][axis] for node in owned})
            else:
                owned = tuple(group[0] for group in scope.groups)
                axis = 0 if len({slots[node][0] for node in owned}) > 1 else 1
                coordinates = sorted({slots[node][axis] for node in owned})
            source = self._columns if axis == 0 else self._rows
            for left, right in zip(coordinates, coordinates[1:]):
                try:
                    boundary = source.index(left)
                except ValueError:
                    continue
                if boundary >= len(source)-1 or source[boundary+1] > right:
                    continue
                key = axis, boundary
                if key not in self._actual:
                    continue
                self._scope[key] = scope.scope
                self._scope_id[key] = scope.id
                self._owners[key] = tuple(scope.members)
                self._reasons[key].append(scope.id)
                self._actual[key] = self._minimum[key]

    def bind_attachment_owners(self, groups) -> None:
        """Attach atomic lane templates to an existing rigid spacing scope."""
        for group in groups:
            if group.mode != "bank_attach":
                continue
            anchors = set(group.members) - set(group.movable)
            for key, members in self._owners.items():
                if self._scope[key] == "shared_pitch" and anchors <= set(members):
                    self._owners[key] = tuple(sorted(set(members) | set(group.movable)))
                    self._reasons[key].append(group.id)

    def register_channel(self, axis, scope_id, owners, *, actual, minimum, demand):
        """Register a measured local boundary alongside floorplan variables."""
        if actual < minimum or minimum < 0:
            raise ValueError("Channel spacing is outside its physical minimum")
        boundary = 1 + max((index for side, index in self._actual if side == axis), default=-1)
        key = axis, boundary
        self._minimum[key] = minimum
        self._preferred[key] = actual
        self._actual[key] = actual
        self._demand[key] = demand
        self._scope[key] = "macro_channel"
        self._scope_id[key] = scope_id
        self._owners[key] = tuple(sorted(owners))
        self._reasons[key] = ["measured_channel"]
        return key

    def expand(self, axis: int, boundary: int, amount: int, reason: str) -> None:
        key = axis, boundary
        if key not in self._actual:
            raise KeyError(f"No spacing boundary for axis {axis}, index {boundary}")
        if amount < 0:
            raise ValueError("Spacing expansion cannot be negative")
        for item in self._scope_members(key):
            self._actual[item] += int(amount)
            self._reasons[item].append(reason)

    def contract(self, axis: int, boundary: int, maximum: int, reason: str) -> bool:
        key = axis, boundary
        if key not in self._actual:
            raise KeyError(f"No spacing boundary for axis {axis}, index {boundary}")
        members = self._scope_members(key)
        targets = {
            item: max(self._minimum[item], int(maximum))
            for item in members
        }
        if all(self._actual[item] <= targets[item] for item in members):
            return False
        for item in members:
            self._actual[item] = targets[item]
            self._reasons[item].append(reason)
        return True

    def observe_route(self, positions, wires, nets, topology) -> None:
        for net_id, group in _wire_groups(wires).items():
            xs = [point[0] for wire in group for point in wire["points"]]
            if len(xs) < 2:
                continue
            for boundary in range(len(self._columns)-1):
                low, high = self._columns[boundary], self._columns[boundary+1]
                if min(xs) < high and max(xs) > low:
                    key = (0, boundary)
                    if key in self._actual:
                        self._reasons[key].append(f"route:{net_id}")
        self.release_unobserved_demand(wires)

    def release_unobserved_demand(self, wires) -> None:
        observed = {
            f"route:{net_id}" for net_id in _wire_groups(wires)
        }
        for key, reasons in self._reasons.items():
            retained = [
                reason for reason in reasons
                if not reason.startswith("route:") or reason in observed
            ]
            self._reasons[key] = retained

    def expand_for_failed_nets(self, failed, floorplan, graph) -> tuple[tuple[int, int], ...]:
        slots = floorplan.slots
        changed = set()
        before = dict(self._actual)
        for net_id in failed:
            sinks = [
                slots[item["id"]] for item in graph.nodes
                if item["id"] in slots and net_id in item["inputs"]
            ]
            source = slots.get(net_id)
            if source is None or not sinks:
                continue
            for sink in sinks:
                for axis, coordinates in ((0, self._columns), (1, self._rows)):
                    low, high = sorted((source[axis], sink[axis]))
                    if low == high:
                        continue
                    for boundary, (left, right) in enumerate(
                        zip(coordinates, coordinates[1:])
                    ):
                        if low < right and high > left:
                            self.expand(
                                axis, boundary, 1, f"failed-net:{net_id}"
                            )
                changed.update(
                    key for key, value in self._actual.items()
                    if value != before.get(key)
                )
        return tuple(sorted(changed))

    def snapshot(self) -> tuple[LocalSpacingDecision, ...]:
        return tuple(
            LocalSpacingDecision(
                axis=axis,
                boundary=boundary,
                minimum=self._minimum[key],
                preferred=self._preferred[key],
                actual=self._actual[key],
                demand=self._demand[key],
                reasons=tuple(self._reasons[key]),
                scope=self._scope[key],
                scope_id=self._scope_id[key],
                owners=self._owners[key],
            )
            for key in sorted(self._actual)
            for axis, boundary in (key,)
        )

    def _update_from_demand(self, axis: int, boundary: int) -> None:
        self._update_actual((axis, boundary))

    def _update_actual(self, key: tuple[int, int]) -> None:
        if not self.geometry.adaptive_space:
            self._actual[key] = self._preferred[key]
            return
        # The first signal uses the physical minimum. Distinct parallel groups
        # require additional local room, but never more than the preference.
        required = max(self._minimum[key], self._demand[key])
        self._actual[key] = min(self._preferred[key], required)

    def _scope_members(self, key: tuple[int, int]) -> tuple[tuple[int, int], ...]:
        scope_id = self._scope_id.get(key)
        if scope_id is None:
            return (key,)
        return tuple(
            item for item, item_scope in sorted(self._scope_id.items())
            if item_scope == scope_id
        )


def _wire_groups(wires):
    result = {}
    for wire in wires:
        net_id = wire.get("net_id")
        if net_id is None:
            continue
        result.setdefault(net_id, []).append(wire)
    return result
