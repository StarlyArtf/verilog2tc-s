"""Mutable signal-geometry objects built from real routed nets."""

from collections import defaultdict
from dataclasses import dataclass

from .tc_network_topology import NetworkTopology
from .tc_topology import Net

Point = tuple[int, int]


def _cells(points: tuple[Point, ...]) -> set[Point]:
    result = set()
    for start, end in zip(points, points[1:]):
        dx = (end[0] > start[0]) - (end[0] < start[0])
        dy = (end[1] > start[1]) - (end[1] < start[1])
        result.update(
            (start[0] + step * dx, start[1] + step * dy)
            for step in range(abs(end[0] - start[0]) + abs(end[1] - start[1]) + 1)
        )
    return result


def _translate(points, dx: int, dy: int):
    return tuple((x + dx, y + dy) for x, y in points)


@dataclass(frozen=True)
class SignalSegment:
    points: tuple[Point, ...]

    @property
    def start(self) -> Point:
        return self.points[0]

    @property
    def end(self) -> Point:
        return self.points[-1]

    @property
    def length(self) -> int:
        return sum(
            abs(b[0] - a[0]) + abs(b[1] - a[1])
            for a, b in zip(self.points, self.points[1:])
        )

    @property
    def cells(self) -> frozenset[Point]:
        return frozenset(_cells(self.points))

    def translate(self, dx: int, dy: int) -> "SignalSegment":
        return SignalSegment(_translate(self.points, dx, dy))


@dataclass(frozen=True)
class PlannedSkeleton:
    """An active pre-placement signal object, before final routing."""

    net_id: int
    group: str | None
    lane: int
    start: int
    end: int
    taps: tuple[tuple[int, int], ...] = ()
    vertical: bool = False

    @property
    def points(self) -> tuple[Point, Point]:
        return ((self.lane, self.start), (self.lane, self.end)) if self.vertical else (
            (self.start, self.lane), (self.end, self.lane)
        )

    @property
    def access_points(self) -> tuple[Point, ...]:
        return tuple(
            (self.lane, value) if self.vertical else (value, self.lane)
            for value in range(self.start, self.end + 1)
        )

    def extend_to(self, coordinate: int) -> "PlannedSkeleton":
        return PlannedSkeleton(
            self.net_id, self.group, self.lane, self.start,
            max(self.end, coordinate), self.taps, self.vertical,
        )

    def attach(self, component: int, point: Point) -> "PlannedSkeleton":
        taps = self.taps
        if not any(node == component for node, _ in taps):
            taps = (*taps, (component, point))
        return PlannedSkeleton(
            self.net_id, self.group, self.lane, self.start,
            max(self.end, point[1] if self.vertical else point[0]), taps,
            self.vertical,
        )

    def translate(self, dx: int, dy: int) -> "PlannedSkeleton":
        lane_delta = dx if self.vertical else dy
        start_delta = dy if self.vertical else dx
        return PlannedSkeleton(
            self.net_id, self.group, self.lane + lane_delta,
            self.start + start_delta, self.end + start_delta,
            tuple((node, (x + dx, y + dy)) for node, (x, y) in self.taps),
            self.vertical,
        )

    def to_dict(self) -> dict:
        return {
            "net": self.net_id,
            "group": self.group,
            "lane": self.lane,
            "start": self.start,
            "end": self.end,
            "vertical": self.vertical,
            "taps": [{"component": node, "point": list(point)} for node, point in self.taps],
        }


@dataclass(frozen=True)
class SignalSkeleton:
    net_id: int
    role: str
    width: int
    group: str | None
    segments: tuple[SignalSegment, ...]
    trunk: tuple[Point, Point] | None
    branches: tuple[SignalSegment, ...]
    connected_pins: frozenset[Point]
    junctions: frozenset[Point]
    access_points: frozenset[Point]
    occupied: frozenset[Point]
    bounds: tuple[int, int, int, int] | None

    def translate(self, dx: int, dy: int) -> "SignalSkeleton":
        def point(value):
            return value[0] + dx, value[1] + dy

        return SignalSkeleton(
            self.net_id,
            self.role,
            self.width,
            self.group,
            tuple(segment.translate(dx, dy) for segment in self.segments),
            None if self.trunk is None else (point(self.trunk[0]), point(self.trunk[1])),
            tuple(segment.translate(dx, dy) for segment in self.branches),
            frozenset(point(value) for value in self.connected_pins),
            frozenset(point(value) for value in self.junctions),
            frozenset(point(value) for value in self.access_points),
            frozenset(point(value) for value in self.occupied),
            None if self.bounds is None else (
                self.bounds[0] + dx,
                self.bounds[1] + dy,
                self.bounds[2] + dx,
                self.bounds[3] + dy,
            ),
        )

    def to_dict(self) -> dict:
        return {
            "net": self.net_id,
            "role": self.role,
            "width": self.width,
            "group": self.group,
            "trunk": [list(self.trunk[0]), list(self.trunk[1])] if self.trunk else None,
            "branches": [[list(a), list(b)] for a, b in (
                (segment.start, segment.end) for segment in self.branches)],
            "connected_pins": [list(point) for point in sorted(self.connected_pins)],
            "junctions": [list(point) for point in sorted(self.junctions)],
            "access_points": [list(point) for point in sorted(self.access_points)],
            "occupied_cells": len(self.occupied),
            "bounds": list(self.bounds) if self.bounds else None,
        }


class SkeletonMap:
    def __init__(self, skeletons: dict[int, SignalSkeleton]):
        self._skeletons = dict(skeletons)

    def __getitem__(self, net_id: int) -> SignalSkeleton:
        return self._skeletons[net_id]

    def __iter__(self):
        return iter(sorted(self._skeletons))

    def __len__(self):
        return len(self._skeletons)

    def get(self, net_id: int, default=None):
        return self._skeletons.get(net_id, default)

    def items(self):
        return ((net_id, self._skeletons[net_id]) for net_id in sorted(self._skeletons))

    def to_dict(self) -> dict:
        return {net_id: skeleton.to_dict() for net_id, skeleton in self.items()}


def _junction_points(segments: tuple[SignalSegment, ...]) -> frozenset[Point]:
    axes = defaultdict(set)
    for segment in segments:
        for start, end in zip(segment.points, segment.points[1:]):
            axis = "h" if start[1] == end[1] else "v"
            for point in _cells((start, end)):
                axes[point].add(axis)
    return frozenset(point for point, directions in axes.items() if len(directions) == 2)


def _build_one(
    net: Net, wires: list[dict], topology: NetworkTopology,
) -> SignalSkeleton:
    segments = tuple(
        SignalSegment(tuple(tuple(point) for point in wire["points"]))
        for wire in wires
        if len(wire.get("points", ())) >= 2
    )
    trunk_segment = min(
        segments,
        key=lambda segment: (-segment.length, segment.points),
        default=None,
    )
    trunk = (
        None if trunk_segment is None
        else (trunk_segment.start, trunk_segment.end)
    )
    branches = tuple(segment for segment in segments if segment is not trunk_segment)
    connected = frozenset(
        point
        for segment in segments
        for point in (segment.start, segment.end)
    )
    junctions = _junction_points(segments)
    occupied = frozenset(
        point for segment in segments for point in segment.cells
    )
    access = set(connected) | set(junctions)
    if trunk_segment is not None:
        access.update(trunk_segment.cells)
    if occupied:
        xs, ys = zip(*occupied)
        bounds = min(xs), min(ys), max(xs), max(ys)
    else:
        bounds = None
    profile = topology.profiles.get(net.id)
    return SignalSkeleton(
        net.id,
        net.role,
        net.width,
        profile.repeated_group if profile else None,
        segments,
        trunk,
        branches,
        connected,
        junctions,
        frozenset(access),
        occupied,
        bounds,
    )


def build_skeletons(
    wires: list[dict], nets: dict[int, Net], topology: NetworkTopology,
) -> SkeletonMap:
    """Build geometry only for nets selected as organizing skeletons."""
    owned = defaultdict(list)
    for wire in wires:
        net_id = wire.get("net_id")
        if net_id in topology.skeletons:
            owned[net_id].append(wire)
    return SkeletonMap({
        net_id: _build_one(nets[net_id], records, topology)
        for net_id, records in sorted(owned.items()) if net_id in nets
    })
