"""
Collision-Free Grid A* MazeRouter + Rip-up-and-Reroute + Strict 0-DRC Checker
for Turing Complete v16 Custom Components (preserved & generalized from our
verified RV32IMAFC/SV32 hardware toolchain).

Strict TC DRC Rules Enforced:
  1. Zero component body overlaps
  2. Zero wire-over-body overlaps (including EXTRA_KEEPOUT like add carry pins)
  3. Zero unintended pin touches
  4. Zero H/V collinear overlaps between different nets
  5. Zero via/corner/endpoint overlaps between different nets (only clean H-vs-V crossings)
  6. Distinct 8x8 macro-cells for all cc_input / cc_output ports
"""
from copy import deepcopy
import hashlib
import json
import heapq
import math
import random
import time
from collections import defaultdict
from dataclasses import dataclass, replace

from .tc_search_budget import (
    PhaseTimeout, checkpoint, current_budget, failure_kind, timed,
)
from .tc_ram import decode_ram
from .tc_recovery import StructureFailure, channel_recovery, failure_code, recovery_event
from .tc_binary import build_custom_component_header, parse_circuit_bytes, serialize_circuit_v16
from .tc_channels import route_channels
from .tc_floorplan import plan as plan_floorplan
from .tc_geometry import MAX_COORD, MIN_COORD, check_geometry, cleanup_wires, footprint
from .tc_ir import TCNetlist
from .tc_layout_config import LayoutConfig
from .tc_layout_metrics import evaluate_layout
from .tc_place import layered_columns, place_compact_grid, refine_columns
from .tc_primitives import DECODER_PINS, GATE_VARIANT_KINDS
from .tc_semantic_metrics import measure as measure_semantic, semantic_cost
from .tc_structure import recognize
from .tc_topology import Net, analyze_nets
from .tc_validation import validate_layout
from .tc_strategy import candidate_cost, quality, search_plan
from .tc_workshop import WorkshopError, bounds, center, center_offset, dimensions, check_canvas, require_size, translate_guides


class RoutingFailure(RuntimeError):
    def __init__(self, message: str, points=()):
        super().__init__(message)
        self.points = points


class MazeRouter:
    DIRECTIONS = ((1, 0), (0, 1), (-1, 0), (0, -1))

    def __init__(self, g: TCNetlist, positions: dict[int, tuple[int, int]], pad: int = 8,
                 config: LayoutConfig | None = None, nets: dict[int, Net] | None = None,
                 rotations: dict[int, int] | None = None, tracks=None, *, ignore_bodies=False):
        self.g = g
        self.positions = positions
        self.rotations = dict(rotations or {})
        self.options = (config or LayoutConfig()).routing
        self.nets = nets or {}
        self.history: dict[tuple[int, int], int] = defaultdict(int)
        self.failed_nets: tuple[int, ...] = ()
        self.failure_cells: dict[int, set[tuple[int, int]]] = {}
        self.pin_access = {}
        self.failed_target = {}
        self.heuristic_weight = 1
        self.search_expansions = 0
        self.net_search_expansions = defaultdict(int)
        self.ripup_attempts = 0
        self.trunk_access_failures = 0
        self.pin_escape_failures = defaultdict(int)
        self.expansion_limit = None
        self.tracks = tracks or {}
        self.guided_spans = {}
        self.cluster_plans = {}
        self.routed_clusters = {}
        self.reserved = {}
        for net, track in self.tracks.items():
            for i in range(track.start, track.end + 1):
                self.reserved.setdefault(track.point(i), {})[int(track.vertical)] = net
        self.body: set[tuple[int, int]] = set()
        self.pin_net: dict[tuple[int, int], int] = {}

        from .tc_geometry import layout_footprint
        from .tc_primitives import wire_inputs

        self.footprints = {
            n["id"]: layout_footprint(n["kind"], positions[n["id"]], self.rotations.get(n["id"], 0))
            for n in g.nodes
        }
        for shape in self.footprints.values():
            if ignore_bodies:
                continue
            if self.body.intersection(shape.body):
                raise AssertionError("Component footprint collision")
            self.body.update(shape.body)
        for node in g.nodes:
            nid = node["id"]
            shape = self.footprints[nid]
            bindings = list(zip(shape.inputs, wire_inputs(node), strict=True))
            if shape.output is not None:
                bindings.append((shape.output, nid))
            for point, source in bindings:
                if point in self.body or point in self.pin_net:
                    raise AssertionError(f"Pin conflict at {point}")
                self.pin_net[point] = source
        xs, ys = zip(*(self.body | self.pin_net.keys() | self.reserved.keys()))

        self.xmin = max(MIN_COORD, min(xs) - pad)
        self.xmax = min(MAX_COORD, max(xs) + pad)
        self.ymin = max(MIN_COORD, min(ys) - pad)
        self.ymax = min(MAX_COORD, max(ys) + pad)

        self.h_occ: dict[tuple[int, int], int] = {}
        self.v_occ: dict[tuple[int, int], int] = {}
        self.via_occ: dict[tuple[int, int], int] = {}
        self.net_paths: dict[int, list[list[tuple[int, int]]]] = defaultdict(list)
        self._owned: dict[int, tuple[set, set, set]] = defaultdict(lambda: (set(), set(), set()))

    @staticmethod
    def _walk(a, b):
        dx = (b[0] > a[0]) - (b[0] < a[0])
        dy = (b[1] > a[1]) - (b[1] < a[1])
        return [(a[0] + i * dx, a[1] + i * dy)
                for i in range(abs(b[0] - a[0]) + abs(b[1] - a[1]) + 1)]

    def _can_use_cell(self, x: int, y: int, orient: int, net_id: int, is_via: bool = False) -> bool:
        if x < self.xmin or x > self.xmax or y < self.ymin or y > self.ymax:
            return False
        if (x, y) in self.body:
            return False
        if self.pin_access and self.pin_access.get((x, y), net_id) != net_id:
            return False
        rails = self.reserved.get((x, y))
        if rails and (any(owner != net_id for owner in rails.values()) if is_via
                      else rails.get(orient, net_id) != net_id):
            return False
        pnet = self.pin_net.get((x, y))
        if pnet is not None and (pnet != net_id or not is_via):
            return False
        v = self.via_occ.get((x, y))
        if v is not None and v != net_id:
            return False
        if is_via:
            h = self.h_occ.get((x, y))
            if h is not None and h != net_id:
                return False
            vo = self.v_occ.get((x, y))
            if vo is not None and vo != net_id:
                return False
            return True
        if orient == 0:
            h = self.h_occ.get((x, y))
            return h is None or h == net_id
        vo = self.v_occ.get((x, y))
        return vo is None or vo == net_id

    def _commit_path(self, net_id: int, pts: list[tuple[int, int]]):
        verts = [pts[0]]
        for i in range(1, len(pts) - 1):
            dx1 = pts[i][0] - pts[i - 1][0]
            dy1 = pts[i][1] - pts[i - 1][1]
            dx2 = pts[i + 1][0] - pts[i][0]
            dy2 = pts[i + 1][1] - pts[i][1]
            if (dx1, dy1) != (dx2, dy2):
                verts.append(pts[i])
        verts.append(pts[-1])
        self._commit_vertices(net_id, verts)

    def _commit_vertices(self, net_id: int, verts: list[tuple[int, int]]):
        horizontal, vertical, vertices = self._owned[net_id]
        for v in verts:
            self.via_occ[v] = net_id
            vertices.add(v)

        for a, b in zip(verts, verts[1:]):
            axis, owned = (self.h_occ, horizontal) if a[1] == b[1] else (self.v_occ, vertical)
            for p in self._walk(a, b):
                axis[p] = net_id
                owned.add(p)

        self.net_paths[net_id].append(verts)

    def _uncommit_net(self, net_id: int):
        self.net_paths.pop(net_id, None)
        self.guided_spans.pop(net_id, None)
        self.routed_clusters.pop(net_id, None)
        for table, points in zip((self.h_occ, self.v_occ, self.via_occ),
                                 self._owned.pop(net_id, ((), (), ()))):
            for point in points:
                table.pop(point, None)

    def _quick_path(self, net_id, source, target, *, escape=False, crossing_first=False):
        """Find a legal straight, L or Z connection without expanding a search grid."""
        sx, sy = source
        tx, ty = target
        xmid, ymid = (sx + tx) // 2, (sy + ty) // 2
        middle = [
            (), ((tx, sy),), ((sx, ty),),
            ((xmid, sy), (xmid, ty)), ((sx, ymid), (tx, ymid)),
        ]
        if escape:
            # Try nearby parallel access rails before starting a grid search.
            for delta in (-8, -6, -4, -2, -1, 1, 2, 4, 6, 8):
                for row in (sy+delta, ty+delta):
                    middle.append(((sx, row), (tx, row)))
                for col in (sx+delta, tx+delta):
                    middle.append(((col, sy), (col, ty)))
        if escape and abs(tx - sx) >= 12:
            # Keep terminal escape stubs in their current access lanes. Changes
            # of row happen on the two channel legs, away from the pin columns.
            entry, leave = sx + 2, tx - 2
            rows = {sy - 6, sy + 6, ty - 6, ty + 6, ymid}
            middle.extend(((entry, sy), (entry, row), (leave, row), (leave, ty))
                          for row in sorted(rows))
        candidates = []
        blocked_vertices = set()
        for turns in middle:
            vertices = list(dict.fromkeys((source, *turns, target)))
            if len(vertices) < 2:
                continue
            if any(a[0] != b[0] and a[1] != b[1] for a, b in zip(vertices, vertices[1:])):
                continue
            unavailable = [point for point in vertices
                           if not self._can_use_cell(*point, 0, net_id, is_via=True)]
            if unavailable:
                blocked_vertices.update(unavailable)
                continue
            score, crossings, path = 0, 0, [source]
            for a, b in zip(vertices, vertices[1:]):
                orientation = int(a[0] == b[0])
                part = self._walk(a, b)
                unavailable = [p for p in part[1:-1]
                               if not self._can_use_cell(*p, orientation, net_id)]
                if unavailable:
                    blocked_vertices.update(unavailable)
                    break
                crosses = self.h_occ if orientation else self.v_occ
                weights = self.options.weights
                score += (len(part) - 1) * weights.length
                if self.history and self.heuristic_weight > 1:
                    score += weights.congestion * sum(self.history.get(p, 0) for p in part[1:])
                count = sum(crosses.get(p, net_id) != net_id for p in part[1:-1])
                crossings += count
                score += weights.crossing * count
                path.extend(part[1:])
            else:
                score += (len(vertices) - 2) * self.options.weights.bend
                if len(vertices) == 4:
                    a, b = vertices[1:3]
                    if abs(a[0] - b[0]) + abs(a[1] - b[1]) <= 2:
                        score += self.options.weights.zigzag
                candidates.append(((crossings, score) if crossing_first else score, path))
        if not candidates and blocked_vertices:
            self.failure_cells.setdefault(net_id, set()).update(blocked_vertices)
        return min(candidates, default=None)

    @timed("routing")
    def _route_pair(
        self,
        net_id: int,
        sources: set[tuple[int, int]],
        target: tuple[int, int],
        max_expansions: int | None = None,
    ) -> list[tuple[int, int]] | None:
        tx, ty = target
        pq = []
        best_g = {}
        parent = {}
        weights = self.options.weights
        budget = self.options.search_budget if max_expansions is None else max_expansions
        if self.expansion_limit is not None:
            budget = min(budget, max(0, self.expansion_limit - self.search_expansions))
        nearest = sorted(sources, key=lambda p: (abs(p[0] - tx) + abs(p[1] - ty), p))[:4]
        fast = [p for source in nearest if (p := self._quick_path(net_id, source, target))]
        fallback = min(fast, default=None)
        if self.tracks:
            if not fallback:
                fallback = min((p for source in nearest
                                if (p := self._quick_path(net_id, source, target, escape=True))),
                               default=None)
            if fallback:
                return fallback[1]
        if fallback:
            direct = min(abs(x - tx) + abs(y - ty) for x, y in nearest)
            if fallback[0] <= direct * weights.length + 2 * weights.bend + 3 * weights.crossing:
                return fallback[1]

        usable_sources = 0
        for sx, sy in sources:
            if not self._can_use_cell(sx, sy, 0, net_id, is_via=True):
                continue
            usable_sources += 1
            h = (abs(tx - sx) + abs(ty - sy)) * weights.length
            st = (sx, sy, -1)
            best_g[st] = 0
            heapq.heappush(pq, (h * self.heuristic_weight, 0, sx, sy, -1))
        if not usable_sources and not fallback:
            self.pin_escape_failures[net_id] += 1

        expansions = 0
        feedback = self.nets.get(net_id) and self.nets[net_id].feedback
        xmin = min([tx, *(p[0] for p in sources)])
        xmax = max([tx, *(p[0] for p in sources)])
        ymin = min([ty, *(p[1] for p in sources)])
        ymax = max([ty, *(p[1] for p in sources)])
        while pq and expansions < budget:
            _, gc, x, y, heading = heapq.heappop(pq)
            if gc > best_g.get((x, y, heading), math.inf):
                continue
            if (x, y) == target:
                if fallback and gc >= fallback[0]:
                    return fallback[1]
                path = [(x, y)]
                cur = (x, y, heading)
                while cur in parent:
                    cur = parent[cur]
                    path.append((cur[0], cur[1]))
                path.reverse()
                return path

            expansions += 1
            self.search_expansions += 1
            self.net_search_expansions[net_id] += 1
            if expansions % 64 == 0:
                checkpoint()
            for new_heading, (dx, dy) in enumerate(self.DIRECTIONS):
                if heading != -1 and new_heading == (heading + 2) % 4:
                    continue
                nx, ny = x + dx, y + dy
                no = new_heading % 2
                is_turn = heading != -1 and heading != new_heading
                if is_turn and not self._can_use_cell(x, y, heading % 2, net_id, is_via=True):
                    self.failure_cells.setdefault(net_id, set()).add((x, y))
                    continue
                is_dst = nx == tx and ny == ty
                if not self._can_use_cell(nx, ny, no, net_id, is_via=is_dst):
                    self.failure_cells.setdefault(net_id, set()).add((nx, ny))
                    continue

                step_cost = weights.length + weights.congestion * self.history.get((nx, ny), 0)
                if is_turn:
                    step_cost += weights.bend
                if dx and not feedback and abs(tx - nx) > abs(tx - x):
                    step_cost += weights.reverse_direction
                if not (xmin <= nx <= xmax and ymin <= ny <= ymax):
                    step_cost += weights.channel_deviation
                if ((nx + dy, ny + dx) in self.body or (nx - dy, ny - dx) in self.body):
                    step_cost += weights.low_clearance
                other_axis = self.h_occ if no else self.v_occ
                if other_axis.get((nx, ny), net_id) != net_id:
                    step_cost += weights.crossing

                ng = gc + step_cost
                nst = (nx, ny, new_heading)
                if ng < best_g.get(nst, math.inf):
                    best_g[nst] = ng
                    parent[nst] = (x, y, heading)
                    h = (abs(tx - nx) + abs(ty - ny)) * weights.length
                    heapq.heappush(pq, (ng + h * self.heuristic_weight, ng, nx, ny, new_heading))

        return fallback[1] if fallback else None

    def seed_trial_wires(self, wires):
        segments = []
        for wire in wires:
            net = wire["net_id"]
            vertices = [p for i, p in enumerate(wire["points"])
                        if i == 0 or p != wire["points"][i-1]]
            if len(vertices) < 2 or not self._can_commit(net, vertices):
                continue
            self._commit_vertices(net, vertices)
            segments.extend((net, (a, b)) for a, b in zip(vertices, vertices[1:]))
        return segments

    def _can_commit(self, net, vertices):
        if any(not self._can_use_cell(*point, 0, net, is_via=True) for point in vertices):
            return False
        return all((a[0] == b[0] or a[1] == b[1]) and
                   all(self._can_use_cell(*p, int(a[0] == b[0]), net)
                       for p in self._walk(a, b)[1:-1])
                   for a, b in zip(vertices, vertices[1:]))

    def segment_retained(self, net, segment):
        a, b = segment
        table = self.v_occ if a[0] == b[0] else self.h_occ
        return all(table.get(p) == net for p in self._walk(a, b))

    def _route_track(self, net_id, source, targets):
        track = self.tracks[net_id]
        points = [source, *targets]
        # Longitudinal coverage follows the actual pins within the reservation.
        projections = [p[0 if not track.vertical else 1] for p in points]
        start = max(track.start, min(projections))
        end = min(track.end, max(projections))
        if track.kind == "Logical Bus":
            # Give the driver a routed access branch to the shared load span.
            # A short apron leaves room for taps without forcing a full-length trunk.
            access_margin = max(8, 2 * self.options.wire_spacing)
            sink_projections = projections[1:]
            start = max(start, min(sink_projections) - access_margin)
            end = min(end, max(sink_projections) + access_margin)
        if end <= start:
            start, end = track.start, track.end

        trunk = [track.point(start), track.point(end)]
        if not self._can_commit(net_id, trunk):
            self.trunk_access_failures += 1
            return False
        self._commit_vertices(net_id, trunk)
        taps = set(self._walk(*trunk))
        reuse = track.kind == "PCL Fanout"
        if reuse:
            # Connect short taps first. Leave distant drivers a single feed into
            # the completed tree instead of duplicating parallel branches.
            axis = 0 if track.vertical else 1
            points.sort(key=lambda p: (abs(p[axis]-track.coordinate), p))
        for point in points:
            if reuse:
                available = {p for p in taps if self._can_use_cell(*p, 0, net_id, is_via=True)}
                if not available:
                    self.trunk_access_failures += 1
                    self._uncommit_net(net_id)
                    return False
                path = self._route_pair(net_id, available, point)
            else:
                path = self._route_pair(net_id, taps, point)
            if path is None:
                self.trunk_access_failures += 1
                self._uncommit_net(net_id)
                return False
            if reuse:
                last = max(i for i, p in enumerate(path) if p in available)
                path = path[last:]
                taps.update(path)
            if len(path) > 1:
                self._commit_path(net_id, path)
        self.guided_spans[net_id] = trunk
        return True

    def _route_clusters(self, net, source):
        """Attach one representative per cluster, then grow its local subtree."""
        tree = {source}
        groups = self.cluster_plans[net]
        for group in groups:
            local = set()
            for target in group:
                starts = local or tree
                available = {p for p in starts if self._can_use_cell(*p, 0, net, is_via=True)}
                path = self._route_pair(net, available, target) if available else None
                if not path:
                    return False
                # Trim reused edges. A branch must not rejoin a different
                # subtree: roll back and use ordinary routing in that case.
                cut = max(i for i, p in enumerate(path) if p in tree)
                if path[cut] not in available:
                    return False
                branch = path[cut:]
                if len(branch) > 1:
                    self._commit_path(net, branch)
                tree.update(branch)
                if local:
                    local.update(branch)
                else:
                    # The representative pin may have only one escape. Allow
                    # taps on the nearby feed, but not on the upstream tree.
                    radius = max(4, max(abs(x-target[0])+abs(y-target[1])
                                        for x, y in group))
                    local.update(branch[-(radius+1):])
        self.routed_clusters[net] = len(groups)
        return True

    def _route_net(self, net_id: int, sp: tuple[int, int], dps: list[tuple[int, int]]) -> bool:
        if net_id in self.guided_spans:
            return True
        if net_id in self.tracks and self._route_track(net_id, sp, dps):
            return True
        if net_id in self.cluster_plans and not self.net_paths.get(net_id):
            if self._route_clusters(net_id, sp):
                return True
            self._uncommit_net(net_id)
        tree_pts = {sp}
        for path in self.net_paths[net_id]:
            for a, b in zip(path, path[1:]):
                tree_pts.update(p for p in self._walk(a, b)
                                if self._can_use_cell(*p, 0, net_id, is_via=True))
        # Maintain nearest-branch distances incrementally. A growing shared
        # tree need only compare remaining sinks against newly added cells.
        remaining = {p: math.inf for p in dps if p not in tree_pts}
        added = tree_pts
        committed_any = bool(self.net_paths[net_id])
        while remaining:
            if len(remaining) > 1:
                for p, distance in remaining.items():
                    remaining[p] = min(distance, min(abs(p[0]-x) + abs(p[1]-y) for x, y in added))
            dst = min(remaining, key=remaining.get)
            del remaining[dst]
            if self.heuristic_weight > 1:
                # Only the failed branch's search frontier is relevant to repair.
                self.failure_cells.pop(net_id, None)
            path = self._route_pair(net_id, tree_pts, dst)
            if path is None:
                self.failed_target[net_id] = dst
                if committed_any:
                    self._uncommit_net(net_id)
                return False
            self._commit_path(net_id, path)
            committed_any = True
            added = {p for p in path if p not in tree_pts
                     and self._can_use_cell(*p, 0, net_id, is_via=True)}
            tree_pts.update(added)
        self.failure_cells.pop(net_id, None)
        self.failed_target.pop(net_id, None)
        return True

    def _reserve_pin_access(self, active):
        """Keep one outward step free for each connected pin on the initial pass."""
        claims = defaultdict(set)
        for node, shape in self.footprints.items():
            dx, dy = self.DIRECTIONS[self.rotations.get(node, 0)]
            for pin in (*shape.inputs, *shape.outputs):
                net = self.pin_net[pin]
                if net not in active:
                    continue
                sign = 1 if pin == shape.output else -1
                point = pin[0] + sign*dx, pin[1] + sign*dy
                if (point not in self.body and point not in self.pin_net
                        and point not in self.reserved and point not in self.h_occ
                        and point not in self.v_occ):
                    claims[point].add(net)
        self.pin_access = {p: next(iter(owners)) for p, owners in claims.items() if len(owners) == 1}

    def _repair_tree(self, net, by_id, locked, radius):
        """Reroute one failed tree and its nearest blocking nets atomically."""
        _, _, source, sinks = by_id[net]
        target = self.failed_target.get(net, source)
        blockers = {}
        frontier = self.failure_cells.get(net, set())
        for point in frontier:
            distance = min(abs(point[0]-x) + abs(point[1]-y) for x, y in (target, source))
            if (distance > radius and radius < 16) or point in self.pin_net:
                continue
            for table in (self.via_occ, self.h_occ, self.v_occ):
                owner = table.get(point)
                if (owner is None or owner == net or owner in locked or owner in self.guided_spans
                        or owner in self.routed_clusters
                        or owner not in by_id):
                    continue
                blockers[owner] = min(distance, blockers.get(owner, distance))
                self.history[point] += 1
        # Expand the eviction set gradually. Do not tear up every tree near
        # every sink, especially when just one remote branch is blocked.
        victims = sorted(blockers, key=lambda n: (blockers[n], len(by_id[n][3]), n))[:radius]
        self.ripup_attempts += len(victims)
        saved = {n: self.net_paths[n] for n in victims}
        for n in victims:
            self._uncommit_net(n)
        committed = False
        try:
            if not self._route_net(net, source, sinks):
                return False
            for n in sorted(victims, key=lambda n: (-len(by_id[n][3]), n)):
                if not self._route_net(n, by_id[n][2], by_id[n][3]):
                    # Remember where the replacement cut off a displaced wire.
                    for p in self.failure_cells.pop(n, ()):
                        if self.h_occ.get(p) == net or self.v_occ.get(p) == net:
                            self.history[p] += 1
                            frontier.add(p)
                    return False
            committed = True
            return True
        finally:
            if not committed:
                if net not in self.failed_target:
                    self.failed_target[net] = target
                    self.failure_cells[net] = frontier
                for n in (net, *victims):
                    self._uncommit_net(n)
                for n, paths in saved.items():
                    for vertices in paths:
                        self._commit_vertices(n, vertices)
                    self.failed_target.pop(n, None)

    @timed("routing")
    def route_all(self, ripup_rounds: int = 10, *, locked_nets=(), fanout_first=None, active_nets=None) -> tuple[bool, int]:
        from .tc_primitives import wire_inputs

        fanout = defaultdict(list)
        for n in self.g.nodes:
            for pi, src in enumerate(wire_inputs(n)):
                if active_nets is None or src in active_nets:
                    fanout[src].append((n["id"], pi))

        nets = []
        for src, sinks in fanout.items():
            if not sinks:
                continue
            sp = self.footprints[src].output
            dps = [self.footprints[dst].inputs[pin] for dst, pin in sinks]
            xs = [sp[0]] + [p[0] for p in dps]
            ys = [sp[1]] + [p[1] for p in dps]
            hpwl = (max(xs) - min(xs)) + (max(ys) - min(ys))
            nets.append((hpwl, src, sp, dps))

        if fanout_first is None:
            from .tc_topology import HIGH_FANOUT
            fanout_first = any(len(loads) >= HIGH_FANOUT for loads in fanout.values())
        self.heuristic_weight = 1
        if fanout_first:
            # Weighted A* favors progress toward distant sinks under the same
            # expansion cap. Hard occupancy and pin legality remain unchanged.
            self.heuristic_weight = 8
            self._reserve_pin_access(fanout)
        nets.sort(key=lambda t: (t[1] not in self.tracks,
                                 -len(t[3]) if fanout_first or t[1] in self.tracks else len(t[3]), t[1]))

        failed = []
        try:
            for _, net_id, sp, dps in nets:
                checkpoint()
                if not self._route_net(net_id, sp, dps):
                    failed.append((net_id, sp, dps))
        finally:
            self.pin_access.clear()

        net_by_id = {net_id: (hpwl, net_id, sp, dps) for hpwl, net_id, sp, dps in nets}
        for attempt in range(ripup_rounds):
            if not failed:
                break
            if fanout_first:
                radius = 2 << min(attempt, 3)
                # Bias later retries toward reaching distant pins without
                # increasing the configured expansion allowance.
                self.heuristic_weight = 8 * (1 + attempt)
                failed = [entry for entry in failed
                          if not self._repair_tree(entry[0], net_by_id, locked_nets, radius)]
                continue
            blockers = set()
            for net_id, sp, dps in failed:
                for px, py in [sp, *dps]:
                    for dx in range(-3, 4):
                        for dy in range(-3, 4):
                            self.history[px + dx, py + dy] += 1
                            for tbl in (self.h_occ, self.v_occ, self.via_occ):
                                b = tbl.get((px + dx, py + dy))
                                if b is not None and b != net_id and b not in locked_nets:
                                    blockers.add(b)
                # A search frontier cell identifies the exact occupied cell
                # that prevented progress. Inspecting only that cell avoids a
                # large neighborhood expansion for every explored frontier.
                explored = sorted(
                    self.failure_cells.get(net_id, ()),
                    key=lambda point: min(
                        abs(point[0] - terminal[0]) + abs(point[1] - terminal[1])
                        for terminal in (sp, *dps)
                    ),
                )[:128]
                for point in explored:
                    self.history[point] += 1
                    for tbl in (self.h_occ, self.v_occ, self.via_occ):
                        b = tbl.get(point)
                        if b is not None and b != net_id and b not in locked_nets:
                            blockers.add(b)
            for b in blockers:
                self._uncommit_net(b)
            self.ripup_attempts += len(blockers)

            to_route = list(failed) + [(b, net_by_id[b][2], net_by_id[b][3]) for b in sorted(blockers)]
            failed = []
            for net_id, sp, dps in to_route:
                if not self._route_net(net_id, sp, dps):
                    failed.append((net_id, sp, dps))

        self.failed_nets = tuple(net for net, _, _ in failed)
        return len(failed) == 0, len(failed)

    def diagnostics(self) -> dict:
        top = sorted(
            self.net_search_expansions.items(),
            key=lambda item: (-item[1], item[0]),
        )[:10]
        labels = {
            node["id"]: node.get("label", "")
            for node in self.g.nodes
        }
        return {
            "astar_expansions": self.search_expansions,
            "max_net_astar_expansions": top[0][1] if top else 0,
            "ripup_attempts": self.ripup_attempts,
            "trunk_access_failures": self.trunk_access_failures,
            "pin_escape_failures": sum(self.pin_escape_failures.values()),
            "top10_astar_nets": [
                {
                    "net_id": net,
                    "label": labels.get(net, ""),
                    "expansions": count,
                    "loads": len(self.nets[net].sinks) if net in self.nets else 0,
                }
                for net, count in top
            ],
        }

    def _net_crossings(self, net):
        horizontal, vertical, _ = self._owned[net]
        return (sum(self.v_occ.get(p, net) != net for p in horizontal)
                + sum(self.h_occ.get(p, net) != net for p in vertical))

    def _reuse_tree_branches(self, net, tree, terminals):
        """Join each branch to the closest available part of the existing net."""
        for target in terminals:
            if target in tree:
                continue
            x, y = target
            available = {p for p in tree if self._can_use_cell(*p, 0, net, is_via=True)}
            ranked = sorted(available, key=lambda p: (abs(p[0]-x)+abs(p[1]-y), p))
            candidates = ranked[:4]
            for axis in (0, 1):
                aligned = next((p for p in ranked if p[axis] == target[axis]), None)
                if aligned is not None and aligned not in candidates:
                    candidates.append(aligned)
            best = min((route for p in candidates if (route := self._quick_path(
                net, p, target, escape=True, crossing_first=True,
            ))), default=None)
            if best is None:
                return False
            path = best[1]
            first = max(i for i, p in enumerate(path) if p in available)
            self._commit_path(net, path[first:])
            tree.update(path[first:])
        return True

    def refine_schematic_routes(self, passes, *, net_ids=None):
        improved = set()
        try:
            return self._refine_schematic_routes(passes, improved, net_ids=net_ids)
        except PhaseTimeout as error:
            # Checkpoints are between committed net edits.
            return {"stopped": str(error), "changed_nets": sorted(improved)}

    @timed("refinement")
    def _refine_schematic_routes(self, passes, improved, *, net_ids=None):
        """Reroute crossing hotspots on fixed geometry using bounded L/Z alternatives."""
        tracked = {"Logical Bus", "Input Access", "Control Spine", "Shared Trunk", "Feedback Corridor"}
        before = sum(self._net_crossings(net) for net in self.net_paths) // 2
        shorten_ties = any(track.kind == "Logical Bus" for track in self.tracks.values())
        for _ in range(passes):
            hot = [(self._net_crossings(net), net) for net in self.net_paths
                   if net_ids is None or net in net_ids]
            changed = False
            for crossings, net in sorted(hot, key=lambda item: (-item[0], item[1])):
                checkpoint()
                if not crossings:
                    break
                old_crossings = self._net_crossings(net)
                if not old_crossings:
                    continue
                old = list(self.net_paths[net])
                old_cells = sum(map(len, self._owned[net][:2])) if shorten_ties else 0
                old_span = self.guided_spans.get(net)
                src = self.footprints[net].output
                sinks = [self.footprints[p.node].inputs[p.index] for p in self.nets[net].sinks]
                sinks.sort(key=lambda p: (abs(p[0]-src[0])+abs(p[1]-src[1]), p))
                track = self.tracks.get(net)
                require_spine = bool(old_span and track and track.kind in tracked)
                self._uncommit_net(net)
                if require_spine:
                    self._commit_vertices(net, old_span)
                    routed = self._reuse_tree_branches(net, set(self._walk(*old_span)), [src, *sinks])
                else:
                    routed = self._reuse_tree_branches(net, {src}, sinks)

                new_crossings = self._net_crossings(net) if routed else old_crossings
                shortened = (routed and shorten_ties and new_crossings == old_crossings
                             and sum(map(len, self._owned[net][:2])) < old_cells)
                if routed and (new_crossings < old_crossings or shortened):
                    # Retain the mandatory shared spine, or use a short access
                    # across a point-to-point corridor without a redundant trunk.
                    if require_spine:
                        self.guided_spans[net] = old_span
                    improved.add(net)
                    changed = True
                else:
                    self._uncommit_net(net)
                    for vertices in old:
                        self._commit_vertices(net, vertices)
                    if old_span:
                        self.guided_spans[net] = old_span
            if not changed:
                break
        after = sum(self._net_crossings(net) for net in self.net_paths) // 2
        return {"crossings_before": before, "crossings_after": after, "changed_nets": sorted(improved)}

    def repair_schematic_channels(self):
        """Release unused reservations, then rip up only failed nets and nearby blockers."""
        unused = self.tracks.keys() - self.guided_spans.keys()
        if not unused:
            return False
        self.tracks = {net: track for net, track in self.tracks.items() if net not in unused}
        for point, axes in list(self.reserved.items()):
            kept = {axis: net for axis, net in axes.items() if net not in unused}
            if kept:
                self.reserved[point] = kept
            else:
                del self.reserved[point]
        return self.route_all(self.options.ripup_iterations)[0]

    def export_wires(self, net_ids=None) -> list[dict]:
        """Export TC wires split cleanly at every corner, pin, and T-junction."""
        wires = []
        for net_id in (self.net_paths if net_ids is None else net_ids):
            polylines = self.net_paths[net_id]
            wbits = self.g.nodes[net_id]["out_bits"]
            color = 4 if wbits == 1 else (6 if wbits == 32 else 2)
            adj = defaultdict(set)
            for verts in polylines:
                for (x0, y0), (x1, y1) in zip(verts, verts[1:]):
                    dx = (1 if x1 > x0 else -1) if x1 != x0 else 0
                    dy = (1 if y1 > y0 else -1) if y1 != y0 else 0
                    steps = max(abs(x1 - x0), abs(y1 - y0))
                    px, py = x0, y0
                    for _ in range(steps):
                        nx, ny = px + dx, py + dy
                        adj[(px, py)].add((nx, ny))
                        adj[(nx, ny)].add((px, py))
                        px, py = nx, ny

            def is_node(p):
                nbrs = list(adj[p])
                if len(nbrs) != 2 or p in self.pin_net:
                    return True
                (x1, y1), (x2, y2) = nbrs
                return (x1 - p[0]) != (p[0] - x2) or (y1 - p[1]) != (p[1] - y2)

            visited_edges = set()
            nodes = [p for p in adj if is_node(p)]
            for start in nodes:
                for nxt in adj[start]:
                    edge = (start, nxt) if start < nxt else (nxt, start)
                    if edge in visited_edges:
                        continue
                    cur, prev = nxt, start
                    visited_edges.add(edge)
                    while not is_node(cur):
                        nbs = [q for q in adj[cur] if q != prev]
                        q = nbs[0]
                        e2 = (cur, q) if cur < q else (q, cur)
                        visited_edges.add(e2)
                        prev, cur = cur, q
                    wires.append({
                        "color": color,
                        "comment": "",
                        "start": start,
                        "end": cur,
                        "points": [start, cur],
                    })
        return wires


def strict_drc_check(tc_comps: list[dict], wires: list[dict]) -> tuple[int, int]:
    """Compatibility entry point for the independent geometry validator."""
    return check_geometry(tc_comps, wires).bounds


def build_tc_comps(g: TCNetlist, positions: dict[int, tuple[int, int]], seed: int = 20261210,
                   rotations: dict[int, int] | None = None) -> list[dict]:
    rng = random.Random(seed)
    tc_comps = []
    in_ui, out_ui = -2, -2
    for n in g.nodes:
        nid = n["id"]
        k = n["kind"]
        ui = 0
        if k == "cc_input":
            ui = in_ui
            in_ui -= 2
        elif k == "cc_output":
            ui = out_ui
            out_ui -= 2
        is_gv = k in GATE_VARIANT_KINDS
        tc_comps.append({
            "kind": k,
            "pos": positions[nid],
            "rot": (rotations or {}).get(nid, 0),
            "permanent_id": rng.randint(1, (1 << 62) - 1),
            "user_label": n["label"],
            "custom_string": n["custom_string"],
            "settings": list(n["settings"]),
            "buffer_size": 0,
            "ui_order": ui,
            "word_size": 1 if k in DECODER_PINS else n["bits"],
            "is_immutable": False,
            "gate_variant": 0 if is_gv else -1,
            "delay_variant": -1 if is_gv else 0,
            "is_little_endian": True,
            "init_data": "zeroes",
            "linked_components": [],
            "selected_programs": {},
        })
    return tc_comps


def route_maze(g: TCNetlist, verbose: bool, config: LayoutConfig | None = None,
               nets: dict[int, Net] | None = None) -> tuple[dict, list[dict]]:
    n_mid = sum(1 for n in g.nodes if n["kind"] not in ("cc_input", "cc_output"))
    base_cols = max(1, min(20, int(round(math.sqrt(max(1, n_mid) * 1.4)))))
    candidates = [
        (base_cols, 10, 6, 8),
        (base_cols, 12, 7, 10),
        (max(1, base_cols + 2), 14, 8, 12),
        (max(1, base_cols + 4), 16, 10, 14),
    ]
    if n_mid > 48:
        candidates[0], candidates[1] = candidates[1], candidates[0]

    config = config or LayoutConfig()
    if nets is None:
        nets = analyze_nets(g)
    failed = ()
    points = ()
    for cols_t, px, py, pad in candidates[:config.layout.layout_feedback_iterations]:
        px = max(px, config.layout.layer_spacing + 7)
        py = max(py, config.layout.component_spacing + 3)
        pos = place_compact_grid(g, cols_target=cols_t, pitch_x=px, pitch_y=py)
        try:
            if config.canvas_target == "foundry":
                require_size(bounds(build_tc_comps(g, pos), ()))
            router = MazeRouter(g, pos, pad=pad, config=config, nets=nets)
        except AssertionError:
            continue
        # A previous failed placement is also congestion evidence even if
        # no individual net crosses the high-fanout threshold.
        ok, nfail = router.route_all(config.routing.ripup_iterations, fanout_first=True if failed else None)
        failed = router.failed_nets
        failed_set = set(failed)
        points = tuple(point for point, net in router.pin_net.items() if net in failed_set)
        if verbose:
            print(f"  [route] cols={cols_t} pitch=({px},{py}) pad={pad} -> ok={ok} (failed={nfail})")
        if ok:
            return pos, router.export_wires()

    names = {net: (nets[net].names or (f"net {net}",)) for net in failed} if nets else failed
    raise RoutingFailure(f"Routing failed for {g.name} ({len(g.nodes)} components); unresolved nets: {names}", points)


@timed("refinement")
def refine_channel_wires(
    graph: TCNetlist, positions: dict, wires: list[dict], nets: dict[int, Net], config: LayoutConfig,
    *, regional=None,
) -> list[dict]:
    """Try straight or short orthogonal detours in the occupied channel layout."""
    if not wires or not config.layout.placement_iterations:
        return wires
    router = MazeRouter(graph, positions, pad=3, config=config, nets=nets)
    local = set()
    protected = set()
    if regional is not None:
        protected = {net for bits in regional["ordered_buses"].values() for _, net in bits}
        protected.update(regional["feedback_nets"])
        local = set(regional["internal_nets"])-protected
        router.expansion_limit = config.optimization.routing_search_budget
        if regional.get("interfaces") and config.hierarchy.local_fallback:
            # Reserve expansions for the incremental boundary repair pass.
            router.expansion_limit -= router.expansion_limit // 5
        regional["channel_shortcuts"] = []
        regional["maze_trials"] = []
        regional["maze_accepted"] = []
    by_net = defaultdict(list)
    for wire in wires:
        net = wire["net_id"]
        router._commit_vertices(net, wire["points"])
        by_net[net].append(wire)

    def cost(net, records):
        weights = config.routing.weights
        crossings = length = zigzags = 0
        corners = defaultdict(set)
        for record in records:
            vertices = record["points"]
            for p, q, r, s in zip(vertices, vertices[1:], vertices[2:], vertices[3:]):
                axes = p[0] == q[0], q[0] == r[0], r[0] == s[0]
                if axes[0] == axes[2] != axes[1] and abs(q[0] - r[0]) + abs(q[1] - r[1]) <= 2:
                    zigzags += 1
            for a, b in zip(record["points"], record["points"][1:]):
                part = router._walk(a, b)
                h = a[1] == b[1]
                other_axis = router.v_occ if h else router.h_occ
                length += len(part) - 1
                crossings += sum(other_axis.get(p, net) != net for p in part[1:-1])
                corners[a].add(h)
                corners[b].add(h)
        bends = sum(len(axes) == 2 for axes in corners.values())
        return (length * weights.length + bends * weights.bend + crossings * weights.crossing
                + zigzags * weights.zigzag)

    targets = {
        net: [router.footprints[p.node].inputs[p.index] for p in nets[net].sinks]
        for net in by_net
    }
    order = sorted((net for net, pins in targets.items()
                    if net not in protected and (net in local or len(pins) == 1
                       or len(pins) >= 3 and len({p[0] for p in pins}) == 1)),
                   key=lambda net: (-cost(net, by_net[net]), net))
    # A single pass is enough for most short nets; later passes revisit only
    # ties and paths made available by earlier rip-up operations.
    for _ in range(min(config.layout.placement_iterations, config.routing.ripup_iterations)):
        changes = 0
        for net in order:
            checkpoint()
            old = by_net[net]
            driver = router.footprints[net].output
            old_cost = cost(net, old)
            router._uncommit_net(net)
            if net in local:
                regional["maze_trials"].append(net)
                router._route_net(net, driver, targets[net])
            elif len(targets[net]) == 1:
                quick = router._quick_path(net, driver, targets[net][0])
                if quick:
                    router._commit_path(net, quick[1])
            else:
                _route_vertical_trunk(router, net, driver, targets[net])
            new = router.export_wires((net,)) if net in router.net_paths else []
            if new and cost(net, new) < old_cost:
                if net in local:
                    regional["maze_accepted"].append(net)
                elif regional is not None:
                    regional["channel_shortcuts"].append(net)
                by_net[net] = [{**wire, "net_id": net} for wire in new]
                changes += 1
            else:
                router._uncommit_net(net)
                for wire in old:
                    router._commit_vertices(net, wire["points"])
        if not changes:
            break
    if regional is not None:
        regional["channel_shortcuts"] = sorted(set(regional["channel_shortcuts"]))
        regional["maze_expansions"] = router.search_expansions
        regional["maze_accepted"] = sorted(set(regional["maze_accepted"]))
    return [wire for records in by_net.values() for wire in records]


def _route_vertical_trunk(router: MazeRouter, net: int, source, targets) -> None:
    """Give loads lined up in one column a shared vertical trunk if it is legal."""
    targets = sorted(targets, key=lambda p: p[1])
    for x in range(targets[0][0] - 1, targets[0][0] - 9, -1):
        taps = [(x, y) for _, y in targets]
        if not all(router._can_use_cell(*p, 1, net, is_via=True) for p in taps):
            continue
        tap_set = set(taps)
        if any(not router._can_use_cell(*p, 1, net) for p in router._walk(taps[0], taps[-1])
               if p not in tap_set):
            continue
        if any(not router._can_use_cell(*p, 0, net)
               for tap, target in zip(taps, targets) for p in router._walk(tap, target)[1:-1]):
            continue
        for start, end in zip(taps, taps[1:]):
            router._commit_vertices(net, [start, end])
        for tap, target in zip(taps, targets):
            router._commit_vertices(net, [tap, target])
        closest = sorted(taps, key=lambda p: (abs(p[1] - source[1]), p[1]))[:5]
        paths = [q for tap in closest if (q := router._quick_path(net, source, tap))]
        if paths:
            router._commit_path(net, min(paths)[1])
            return
        router._uncommit_net(net)


@dataclass
class Candidate:
    name: str
    positions: dict
    circuit: dict
    metrics: dict
    trace: dict
    score: float


def _select_candidates(candidates: list[Candidate], layout: str) -> list[Candidate]:
    """Order candidates, with an area guard for semantically close layouts."""
    def mandatory(candidate):
        return candidate.metrics.get("mandatory_invariant_failures", 0)

    if layout in {"blackbox", "blackbox-extreme"}:
        return sorted(candidates, key=lambda c: (
            mandatory(c), c.metrics["area"], c.metrics["wire_length"], c.score))
    if layout == "topology":
        return sorted(candidates, key=lambda candidate: (
            mandatory(candidate),
            0 if candidate.name.startswith("topology-") else 1,
            candidate.score,
            candidate.name,
        ))
    if layout != "semantic":
        return sorted(candidates, key=lambda candidate: (
            mandatory(candidate), candidate.score, candidate.name))
    legal = [candidate for candidate in candidates if mandatory(candidate) == 0]
    if not legal:
        legal = list(candidates)
    packed = [candidate for candidate in legal if "+packed" in candidate.name]
    if not packed:
        return sorted(candidates, key=lambda candidate: (
            mandatory(candidate), candidate.score, candidate.name))
    best_packed = min(packed, key=lambda candidate: (candidate.score, candidate.name))
    packed_area = max(1, best_packed.metrics["width"] * best_packed.metrics["height"])

    def selection_score(candidate):
        score = candidate.score
        area = max(1, candidate.metrics["width"] * candidate.metrics["height"])
        if ("+packed" not in candidate.name and area > packed_area * 1.6
                and candidate.score <= best_packed.score + 0.06):
            # The exact semantic scores are normalized and can hide a 3x global
            # area expansion. Prefer the legal compact legalization when the
            # architecture loss is small; both still passed DRC/LVS.
            return max(score, best_packed.score) + 1e-6
        return score

    return sorted(candidates, key=lambda candidate: (
        mandatory(candidate), selection_score(candidate), candidate.score, candidate.name))


def _physical_routing_report(graph, recognition, board, trace):
    """Recover diagnostics from the final board instead of a planning trace."""
    from .tc_routing_readback import inspect_routes
    from .tc_routing_skeleton import build_skeleton

    positions = {
        index: tuple(component["pos"])
        for index, component in enumerate(board["components"])
    }
    context = {
        "region_of": dict(trace.get("region_of", {})),
        "regions": dict(trace.get("regions", {})),
        "datapath": tuple(recognition.datapath),
    }
    inspected = inspect_routes(graph, board, context)
    tracks = []
    for net_id, net_wires in inspected.wires.items():
        for wire in net_wires:
            points = [tuple(point) for point in wire["points"]]
            for start, end in zip(points, points[1:]):
                tracks.append({
                    "net": net_id,
                    "direction": "vertical" if start[0] == end[0] else "horizontal",
                    "start": list(start),
                    "end": list(end),
                    "length": abs(end[0]-start[0]) + abs(end[1]-start[1]),
                })
    return {
        "source": "final v16 readback geometry",
        "metrics": inspected.metrics,
        "nets": inspected.nets,
        "wires": inspected.wires,
        "crossings": {
            f"{point[0]},{point[1]}": list(owners)
            for point, owners in inspected.crossings.items()
        },
        "hotspots": {
            f"{point[0]},{point[1]}": count
            for point, count in inspected.hotspots.items()
        },
        "actual_wire_tracks": tracks,
        "skeleton": build_skeleton(recognition, positions),
    }


def route_and_emit(
    g: TCNetlist,
    custom_id: int | None = None,
    description: str = "",
    verbose: bool = True,
    layout: str = "auto",
    config: LayoutConfig | None = None,
    debug: dict | None = None,
    use_provenance: bool = True,
    use_logical_buses: bool = True,
    _affinity_level=None,
    topology_feedback: bool | None = None,
    fallback: str | None = None,
    target: str = "foundry",
    locked_pins: dict | None = None,
) -> tuple[bytes, dict]:
    """Select a fully connected layout and verify its serialized representation."""
    if layout not in ("auto", "semantic", "topology", "constructive", "channels", "maze", "pcl", "blackbox", "blackbox-extreme"):
        raise ValueError(f"Unknown layout: {layout!r}")
    if locked_pins is not None:
        from .tc_pin_map import validate_pins
        if target != "foundry":
            raise ValueError("Pin maps require a Foundry export")
        validate_pins(locked_pins, g)
        topology_feedback = False  # Avoid unconstrained re-placement after the final lock.
    if topology_feedback is None:
        topology_feedback = layout == "auto"
    if topology_feedback and layout not in {"auto", "topology"}:
        raise ValueError("Physical feedback requires auto or topology layout")
    if not g.nodes:
        raise ValueError("Cannot lay out an empty module")
    from .tc_config_resolver import ConfigResolver

    started = time.perf_counter()
    from .tc_workshop import CANVASES
    if target not in CANVASES:
        raise ValueError(f"Unknown export target: {target}")
    if target == "architecture":
        if custom_id not in (None, 0):
            raise ValueError("An architecture board cannot have a custom component ID")
        custom_id = 0
    config = replace(config or ConfigResolver.resolve(mode=layout).config, canvas_target=target)
    if fallback is None:
        fallback = "adaptive" if layout in {"auto", "topology"} else "local"
    if fallback not in {"strict", "local", "adaptive"}:
        raise ValueError(f"Unknown fallback policy: {fallback}")
    if fallback == "strict":
        config = replace(config, hierarchy=replace(config.hierarchy, local_fallback=False))
    nets = analyze_nets(g)
    recognition = recognize(g, nets, use_provenance=use_provenance)
    hierarchy_scopes = ()
    if g.instance_paths:
        from .tc_hierarchy_regions import hierarchy_scope_report
        hierarchy_scopes = hierarchy_scope_report(g)
        if debug is not None:
            debug["hierarchy_scopes"] = hierarchy_scopes
    if not use_logical_buses:
        recognition.logical_buses.clear()
    elapsed = time.perf_counter()-started
    plan = search_plan(g, recognition, config, layout, fallback)
    report = {"target": target, "requested": layout, "effort": config.effort, "fallback": fallback,
              "engines": plan.engines, "compare": plan.compare, "reason": plan.reason,
              "features": dict(plan.features or {}), "attempts": []}
    rejected = report["rejections"] = []
    if debug is not None:
        debug.update(search=report, rejected=rejected)
    best = None
    successes = 0
    engine_trials = []
    budget = current_budget(config)
    feedback_available = topology_feedback
    for engine_index, engine in enumerate(plan.engines):
        trial = {"recognition_seconds": elapsed}
        begin = time.perf_counter()
        try:
            with budget.activate():
                blob, stats = _emit_strategy(
                    g, custom_id, description, verbose, engine, config, trial,
                    nets, recognition, _affinity_level, feedback_available,
                    locked_pins=locked_pins, automatic=layout == "auto", allow_global_relayout=fallback == "adaptive",
                )
        except (AssertionError, RuntimeError, ValueError, PhaseTimeout) as error:
            failures = trial.get("rejected") or [{"candidate": engine, "error": str(error),
                                                   "code": failure_code(error, "routing")}]
            rejected.extend(recovery_event(engine, entry) for entry in failures)
            can_switch = engine_index + 1 < len(plan.engines) and not budget.exhausted & {"routing", "placement"}
            rejected[-1]["action"] = "next_engine" if can_switch else ("retain_stable" if best else "stop")
            report["attempts"].append({"engine": engine, "seconds": time.perf_counter()-begin,
                                       "error": str(error)})
            if budget.exhausted & {"routing", "placement"}:
                break
            continue
        rejected.extend(recovery_event(engine, entry) for entry in trial["rejected"])
        engine_trials.append({
            "engine": engine,
            "candidates": list(trial.get("candidates", ())),
        })
        if "adaptive_topology" in stats:
            policy = stats["adaptive_topology"]
            report.setdefault("feedback_trials", []).append({
                "engine": engine, "status": policy["status"], "selected": policy["selected"],
                "board_trials": policy.get("board_trials", 0),
                "astar_expansions": policy.get("astar_expansions", 0),
                "reason": policy.get("fallback_reason") or policy.get("reason"),
                "baseline": policy.get("baseline_layout"),
                "baseline_cost": policy.get("baseline_cost"),
                "selected_cost": policy.get("selected_cost"),
                "board_trial_limit": policy.get("board_trial_limit"),
            })
            # An engine comparison cannot multiply the effort allowance.
            if policy["status"] != "not_triggered":
                feedback_available = False
        rank = quality(stats, config)
        report["attempts"].append({"engine": engine, "seconds": time.perf_counter()-begin,
                                   "layout": stats["layout"], "rank": rank,
                                   "canvas": stats["canvas"],
                                   **({"workshop": stats["workshop"]} if "workshop" in stats else {})})
        if best is None or rank < best[0]:
            best = rank, engine, blob, stats, trial
        successes += 1
        if successes >= plan.compare or budget.exhausted & {"routing", "placement"}:
            break
    report["budget"] = budget.report()
    if best is None:
        kind = failure_kind(budget, rejected)
        report.update(completion="failed", failure_kind=kind, selected=None,
                      seconds=time.perf_counter()-started)
        raise RoutingFailure(
            f"No legal complete layout for {g.name}: failure={kind}; {rejected}"
        )
    _, engine, blob, stats, trial = best
    topology = trial["trace"].get("topology", {})
    scopes = []
    if (engine != layout if layout != "auto" else "error" in report["attempts"][0]):
        scopes.append("engine_switch")
    if topology.get("topology_channel_fallback"):
        scopes.append("global_relayout")
    elif topology.get("final_route_mode") == "maze_unseeded" and topology.get("seed_retry"):
        scopes.append("global_reroute")
    if any(entry["engine"] == engine and entry["action"] == "next_candidate" for entry in rejected):
        scopes.append("candidate_replacement")
    if any(entry["engine"] == engine and entry["action"] == "retain_stable" for entry in rejected):
        scopes.append("feedback_rollback")
    if trial["trace"].get("regional", {}).get("local_repairs"):
        scopes.append("local_replacement")
    if trial.get("local_portfolio", {}).get("local_fallbacks"):
        scopes.append("local_replacement")
    if trial.get("constructive", {}).get("fallback_components"):
        scopes.append("local_replacement")
    report.update(selected_engine=engine, selected=stats["layout"], fallback_scopes=list(dict.fromkeys(scopes)),
                  final_route_mode=topology.get("final_route_mode"),
                  whole_circuit_fallback=bool({"engine_switch", "global_relayout"} & set(scopes)),
                  completion=("accepted_with_budget_exhausted" if budget.exhausted
                              else "accepted"),
                  failure_kind=None,
                  seconds=time.perf_counter()-started)
    if "local_portfolio" in stats:
        report["local_portfolio"] = stats["local_portfolio"]
    if "packing" in trial:
        report["packing"] = trial["packing"]
        report["ignore_component_bodies"] = engine == "blackbox-extreme"
        report["compaction_order"] = trial["trace"].get("cut_order")
    stats["search"] = report
    report["unit_trials"] = trial.get("unit_trials", [])
    report["hierarchy_trials"] = trial.get("hierarchy_trials", [])
    if debug is not None:
        from .tc_region_physical import physical_report
        trial["physical_regions"] = physical_report(recognition, trial["logical_board"]["components"])
    if recognition.regions:
        positions = [part["pos"] for part in trial["logical_board"]["components"]]
        stats["inferred_regions"] = [r.report(positions) for r in recognition.regions]
        report["inferred_regions"] = [r.id for r in recognition.regions]
        trial["inferred_regions"] = stats["inferred_regions"]
    report["regional_candidates"] = [
        {"name": c["name"], "score": c["score"], "selected": c["name"] == stats["layout"]}
        for c in trial["candidates"] if "regional" in c
    ]
    if "regional" in trial["trace"]:
        stats["regional"] = trial["trace"]["regional"]
    if debug is not None:
        debug.update(trial)
        debug["engine_trials"] = engine_trials
        debug["rejected"] = rejected
    if verbose:
        print(f"  [search] {config.effort} {layout} -> {stats['layout']}, "
              f"whole-circuit fallback={report['whole_circuit_fallback']}")
    return blob, stats


def _emit_strategy(g, custom_id, description, verbose, layout, config, requested,
                   nets, recognition, _affinity_level, topology_feedback, *, automatic,
                   allow_global_relayout, locked_pins=None):
    from .tc_geometry import layout_footprint
    from .tc_validation import layout_components, physical_components

    started = time.perf_counter()
    candidates: list[Candidate] = []
    rejected = requested["rejected"] = []
    large = len(g.nodes) > config.topology.flat_leaf_component_limit

    from .tc_architecture import read_architecture, test_device
    target = config.canvas_target
    extreme = layout == "blackbox-extreme"

    def export_shapes(parts):
        if target == "architecture":
            devices = (test_device(part, keep_pin=True) for part in parts)
            return [footprint(c["kind"], c["pos"], c["rot"]) for c in devices]
        return None

    def center_candidate(parts, routes):
        return center(parts, routes, shapes=export_shapes(parts), target=target,
                      preserve_phase=layout == "constructive" and target == "foundry")

    def evaluate(name, positions, wires, trace, duration, rotations=None):
        if not config.placement.allow_rotations and any((rotations or {}).values()):
            raise RuntimeError("Rotation disabled by placement.allow_rotations")
        board = {"components": build_tc_comps(
            g, positions, seed=config.layout.seed, rotations=rotations,
        ), "wires": wires}
        physical = {"components": physical_components(board["components"]), "wires": wires}
        # Include routing detours and full footprints before route scoring.
        box = bounds(physical["components"], wires, shapes=export_shapes(physical["components"]))
        center_offset(physical["components"], box, target=target)
        geometry = validate_layout(g, physical, ignore_bodies=extreme)
        logical = layout_components(g, physical["components"])
        if logical != board["components"] and any(
            decoded["pos"] != supplied["pos"] or decoded["rot"] != supplied["rot"]
            for decoded, supplied in zip(logical, board["components"], strict=True)
        ):
            raise ValueError("Logical decoder pin escaped its physical pad")
        geometry = replace(geometry, footprints=[
            layout_footprint(c["kind"], c["pos"], c["rot"]) for c in logical
        ])
        if layout == "constructive":
            from .tc_layout_invariants import validate_schematic
            constraints = trace["constructive"]
            validate_schematic(g, recognition, board["components"], geometry.footprints,
                               (constraints["input_gap"], constraints["output_gap"]))
        if layout == "topology" and trace.get("topology") is not None:
            from .tc_layout_invariants import check_port_boundaries
            check_port_boundaries(board["components"], geometry.footprints, gaps=(2, 2))
        if layout in {"blackbox", "blackbox-extreme"}:
            from .tc_blackbox import check_boundary
            check_boundary(board["components"], geometry.footprints, wires)
        metrics = evaluate_layout(board, g, geometry, nets, trace.get("channels"))
        width, height = dimensions(box)
        metrics.update(width=width, height=height, area=width*height)
        from .tc_layout_invariants import check_invariants, mandatory_failures
        failures = mandatory_failures(check_invariants(g, recognition, positions))
        if failures:
            raise StructureFailure(failures[0])
        metrics["candidate_seconds"] = duration
        metrics["semantic"] = measure_semantic(recognition, board, geometry)
        metrics["mandatory_invariant_failures"] = metrics["semantic"]["mandatory_invariant_failures"]
        metrics["semantic_score"] = semantic_cost(metrics["semantic"])
        score = candidate_cost(metrics, config, len(physical["components"]))
        return Candidate(name, positions, board, metrics, trace, score)

    def recover(name, attempt, error, plan):
        code, action, plan = channel_recovery(
            error, plan, recognition, attempt+1 < config.layout.layout_feedback_iterations)
        rejected.append({"candidate": name, "stage": "routing", "attempt": attempt,
                         "code": code, "action": action, "error": str(error)})
        return action, plan

    def plan_key(plan):
        return (tuple(sorted(plan.slots.items())), tuple(map(tuple, plan.equidistant_x)),
                tuple(map(tuple, plan.equidistant_y)), tuple(sorted(plan.column_gaps.items())),
                tuple(sorted(plan.row_gaps.items())), tuple(repr(guide) for guide in plan.guides
                if guide["kind"] in {"regional_bands", "routing_skeleton"}))

    def generate():
        if layout == "pcl":
            from .tc_pcl import plan_products, route_products
            plan = plan_products(g, nets, recognition)
            legacy_trunks = dict(plan.trunks)
            variants = {"fast": 1, "thorough": 8}.get(config.effort, 6)
            for variant in range(variants):
                plan.trunks = dict(legacy_trunks)
                transport_policy = "legacy" if variant < 4 else "cost"
                begin = time.perf_counter()
                name = f"pcl-{variant}"
                try:
                    pos, wires, rotations, trace = route_products(
                        g, nets, config, plan, variant,
                        transport_policy=transport_policy,
                    )
                    candidates.append(evaluate(name, pos, wires, {"pcl": trace},
                                               time.perf_counter() - begin, rotations))
                    plan.connected = True
                except PhaseTimeout:
                    raise
                except (AssertionError, RuntimeError, ValueError) as error:
                    rejected.append({"candidate": name, "stage": "pcl", "error": str(error)})
            return
        if layout == "topology":
            begin = time.perf_counter()
            try:
                from .tc_topology_layout import layout_topology
                topology = layout_topology(
                    g, config, recognition=recognition, allow_global_relayout=allow_global_relayout,
                    max_expansions=config.optimization.topology_expansion_budget,
                    **({"_affinity_level": _affinity_level} if _affinity_level is not None else {}),
                )
                trace = {"topology": topology.trace}
                candidates.append(evaluate(
                    "topology-channels-fallback" if topology.trace.get("topology_channel_fallback")
                    else "topology-adaptive",
                    topology.positions, topology.wires, trace,
                    time.perf_counter() - begin, rotations=topology.rotations,
                ))
                requested["topology"] = {
                    **topology.trace,
                    "profiles": topology.trace["topology"]["profiles"],
                    "groups": topology.trace["topology"]["groups"],
                    "skeleton_nets": topology.trace["topology"]["skeletons"],
                    "decisions": topology.decisions,
                    "metrics": topology.metrics,
                }
            except (AssertionError, RuntimeError, ValueError, KeyError) as error:
                rejected.append({"candidate": "topology-adaptive", "error": str(error),
                                 "code": failure_code(error, "routing")})
            requested["placement_seconds"] = time.perf_counter() - begin

        if layout == "constructive":
            begin = time.perf_counter()
            try:
                from .tc_constructive import construct_layout
                requested_beam = config.placement.constructive_beam_width
                constructive = construct_layout(
                    g, config, recognition=recognition,
                    allow_recovery=config.hierarchy.local_fallback,
                    beam_width=requested_beam if len(g.nodes) <= 64 else min(2, requested_beam),
                    max_frontier_choices=config.placement.frontier_limit,
                    max_candidates=config.placement.constructive_candidate_limit,
                    max_expansions=(
                        config.optimization.constructive_expansion_budget
                        if len(g.nodes) <= 64
                        else min(12000, config.optimization.constructive_expansion_budget)
                    ),
                )
                trace = {"constructive": constructive.trace}
                candidates.append(evaluate(
                    "constructive-beam", constructive.positions, constructive.wires, trace,
                    time.perf_counter()-begin, rotations=constructive.rotations,
                ))
                requested["constructive"] = {
                    **constructive.trace,
                    "decisions": constructive.decisions,
                    "fallback_components": constructive.fallback_components,
                    "cost": constructive.cost,
                }
            except (AssertionError, RuntimeError, ValueError) as error:
                rejected.append({"candidate": "constructive-beam", "error": str(error),
                                 "code": failure_code(error, "routing")})
            requested["placement_seconds"] = time.perf_counter() - begin

        if layout == "semantic":
            begin = time.perf_counter()
            seen = set()
            for orientation in ("wide", "tall"):
                for compact in (False, True):
                    try:
                        floorplan = plan_floorplan(g, recognition, config, orientation=orientation,
                                                   compact=compact)
                    except (AssertionError, RuntimeError) as error:
                        rejected.append({
                            "candidate": f"semantic-{orientation}"
                                         + ("+packed" if compact else ""),
                            "stage": "floorplan",
                            "error": str(error),
                        })
                        continue
                    # The compact flag also controls route spacing even when
                    # its legalized slots happen to match the readable plan.
                    signature = plan_key(floorplan), compact
                    if signature in seen:
                        continue
                    seen.add(signature)
                    suffix = "+packed" if compact else ""
                    name = f"semantic-{orientation}{suffix}"
                    routing_config = (
                        replace(config, objective="compact")
                        if compact else config
                    )
                    from .tc_layout_invariants import spacing_conflicts
                    conflict = next(spacing_conflicts(g, recognition, floorplan.slots), None)
                    if conflict:
                        rejected.append({"candidate": name, "stage": "structure_preflight",
                                         "error": str(conflict)})
                        continue
                    for attempt in range(config.layout.layout_feedback_iterations):
                        trace = {"floorplan": floorplan}
                        try:
                            pos, wires = route_channels(g, config=routing_config, net_info=nets,
                                                        floorplan=floorplan, feedback=attempt,
                                                        trace=trace)
                            candidate = evaluate(name, pos, wires, trace, time.perf_counter() - begin)
                            candidates.append(candidate)
                        except (AssertionError, RuntimeError) as error:
                            action, floorplan = recover(name, attempt, error, floorplan)
                            if action == "next_plan":
                                break
                            continue
                        # The base channel result is already complete. Optional
                        # refinement is a separate transaction and must never
                        # turn a successful floorplan into a routing failure.
                        try:
                            refined = refine_channel_wires(g, pos, wires, nets, routing_config)
                            if refined != wires:
                                candidates.append(evaluate(
                                    name+"+refine", pos, refined, trace,
                                    time.perf_counter()-begin,
                                ))
                        except (AssertionError, RuntimeError, ValueError, KeyError) as error:
                            rejected.append({
                                "candidate": name+"+refine", "stage": "refinement",
                                "attempt": attempt, "action": "retain_candidate",
                                "code": failure_code(error, "refinement"),
                                "error": str(error),
                            })
                        break
                    # Use the semantic structure floorplan as the input to the
                    # detailed router. This is a Semantic placement/route
                    # candidate, not a switch to another layout backend.
                    if 12 <= len(g.nodes) <= 64 or (
                            compact and len(g.nodes) > 64 and config.effort != "fast"):
                        positions = {node: (column*8, row*8)
                                     for node, (column, row) in floorplan.slots.items()}
                        for pad in (5, 8):
                            begin_maze = time.perf_counter()
                            try:
                                router = MazeRouter(g, positions, pad=pad, config=config, nets=nets)
                                ok, failures = router.route_all(config.routing.ripup_iterations)
                                if ok:
                                    trace_maze = dict(trace)
                                    trace_maze["maze_pad"] = pad
                                    candidates.append(evaluate(
                                        name+"+maze", positions, router.export_wires(), trace_maze,
                                        time.perf_counter()-begin_maze))
                                    break
                                rejected.append({"candidate": name+"+maze", "pad": pad,
                                                 "error": f"{failures} unresolved nets"})
                            except (AssertionError, RuntimeError) as error:
                                rejected.append({"candidate": name+"+maze", "pad": pad,
                                                 "error": str(error)})
            requested["placement_seconds"] = time.perf_counter() - begin

        if layout in {"blackbox", "blackbox-extreme"}:
            from .tc_blackbox import pack_and_route
            begin = time.perf_counter()
            attempts = requested["packing"] = []
            positions, wires = pack_and_route(g, recognition, config, nets, attempts, verbose, extreme=extreme)
            from .tc_blackbox_compaction import compact
            base = evaluate(layout, positions, wires, {"packing": attempts},
                            time.perf_counter() - begin)
            candidates.append(base)
            cuts = attempts[-1]["compaction"] = []
            passes = {"fast": ("xy",), "normal": ("xy", "yx"),
                      "thorough": ("xy", "yx", "xyxy", "yxyx")}
            for order in passes[config.effort]:
                begin = time.perf_counter()
                entry = {"order": order, "before": base.metrics["area"]}
                cuts.append(entry)
                try:
                    axes = ["xy".index(axis) for axis in order]
                    pos, paths = compact(g, recognition, positions, wires, axes, ignore_bodies=extreme)
                    trial = evaluate(layout, pos, paths, {"packing": attempts, "cut_order": order},
                                     time.perf_counter() - begin)
                except (ValueError, AssertionError, RuntimeError) as error:
                    entry["error"] = str(error)
                    continue
                entry["after"] = trial.metrics["area"]
                if trial.metrics["area"] < base.metrics["area"]:
                    candidates.append(trial)
            # Keep the verified orthogonal solution until the shortcut board
            # also passes validation and v16 readback.
            from .tc_diagonal import shortcuts
            chosen = _select_candidates(candidates, layout)[0]
            begin = time.perf_counter()
            try:
                paths = shortcuts(g, chosen.positions, chosen.circuit["wires"], ignore_bodies=extreme)
                diagonal = evaluate(layout, chosen.positions, paths,
                                    {**chosen.trace, "shortcuts": True}, time.perf_counter()-begin)
                if diagonal.metrics["diagonal_steps"]:
                    candidates.append(diagonal)
            except (AssertionError, RuntimeError, ValueError) as error:
                attempts[-1]["shortcut_error"] = str(error)
        if layout == "maze":
            begin = time.perf_counter()
            try:
                positions, wires = route_maze(g, verbose, config, nets)
                candidates.append(evaluate("maze", positions, wires, {}, time.perf_counter() - begin))
            except (AssertionError, RuntimeError) as error:
                rejected.append({"candidate": "maze", "error": str(error),
                                 "code": failure_code(error, "routing"), "points": getattr(error, "points", ())})
        if layout == "channels":
            begin = time.perf_counter()
            from .tc_channels import column_slots, compact_columns
            from .tc_layout_invariants import spacing_conflicts
            from .tc_strategy import structured_columns
            plans = []
            hierarchy_cache = None
            if g.instance_paths:
                from .tc_hierarchy_regions import (
                    HierarchyLayoutCache, hierarchy_parent_strategies,
                )
                hierarchy_cache = HierarchyLayoutCache()
                plans.extend((
                    ("hierarchical-regions" if strategy == "balanced"
                     else "hierarchical-connectivity", None)
                    for strategy in hierarchy_parent_strategies(g, config)
                ))
            if config.layout.style != "hierarchical" or any(
                    item.kind in {"carry_chain", "register_bank", "repeat"} for item in recognition.structures):
                width = max(3, min(32, round(math.sqrt(len(g.nodes)) * .86)))
                if automatic:
                    plans.append(("regional-columns", width))
                    if recognition.regions and config.effort != "fast":
                        plans.append(("regional-guided", width))
                    if config.effort != "fast":
                        plans.append(("regional-interface", width))
                    from .tc_region_physical import grid_capacity
                    cols, rows = grid_capacity(config)
                    if width > cols or len(g.nodes) > width * rows:
                        plans.insert(0, ("regional-fit", max(3, min(cols, math.ceil(len(g.nodes)/rows)+2))))
                    if config.effort == "thorough":
                        plans.append(("regional-standard", width))
                        if recognition.regions:
                            plans.append(("regional-standard-guided", width))
                        plans.append(("regional-standard-interface", width))
                plans.append(("balanced-columns", width))
                if large and config.layout.layout_feedback_iterations > 2:
                    plans.append(("balanced-narrow", max(3, (2 * width) // 3)))
                if large and config.effort == "thorough":
                    plans.append(("balanced-wide", (4 * width) // 3))
            plans.extend([("layered", None), ("layered-folded", None)])
            placement_time = time.perf_counter() - begin
            seen_hierarchy_plans = {}
            for name, count in plans:
                if candidates and config.effort == "fast":
                    break
                # Avoid building a layered graph for a successful rigid floorplan.
                if (name.startswith("layered") and count is None and
                        any(c.trace.get("rigid_regions") or c.trace.get("hierarchy_regions")
                            for c in candidates)):
                    break
                begin = time.perf_counter()
                region = columns = regional = None
                if name in {"hierarchical-regions", "hierarchical-connectivity"}:
                    from .tc_hierarchy_regions import hierarchy_floorplan
                    try:
                        region = hierarchy_floorplan(
                            g, recognition, config,
                            strategy="connectivity"
                            if name == "hierarchical-connectivity" else "balanced",
                            cache=hierarchy_cache,
                        )
                    except (AssertionError, RuntimeError, ValueError, KeyError) as error:
                        rejected.append({
                            "candidate": name, "stage": "hierarchy",
                            "error": str(error),
                        })
                        continue
                    if region is None:
                        continue
                    parent = next(
                        (guide for guide in region.guides
                         if guide["kind"] == "hierarchy_parent"),
                        {},
                    )
                    plan_signature = plan_key(region)
                    duplicate = plan_signature in seen_hierarchy_plans
                    requested.setdefault("hierarchy_trials", []).append({
                        "candidate": name,
                        "strategy": parent.get("strategy"),
                        "box_count": parent.get("box_count"),
                        "cache": parent.get("cache", {}),
                        "duplicate": duplicate,
                        "duplicate_of": seen_hierarchy_plans.get(plan_signature),
                    })
                    if duplicate:
                        continue
                    seen_hierarchy_plans[plan_signature] = name
                elif count:
                    try:
                        region = structured_columns(g, recognition, config, count)
                        if name.startswith("regional-"):
                            from .tc_regions import regional_plan
                            placement = config.placement
                            if name.startswith("regional-standard"):
                                # Retain the standard neighbourhood when expanding a greedy search.
                                from .tc_config_resolver import ConfigResolver
                                limit = ConfigResolver.resolve(mode="auto").config.placement.candidate_limit
                                if placement.candidate_limit <= limit:
                                    continue
                                placement = replace(placement, candidate_limit=limit)
                            variant = name.removeprefix("regional-standard-").removeprefix("regional-")
                            proposal = regional_plan(g, recognition, replace(config, placement=placement),
                                                     count, region, guided=variant in {"guided", "interface", "fit"})
                            if proposal is None:
                                continue
                            region, regional = proposal
                            regional["candidate_limit"] = placement.candidate_limit
                            if variant in {"interface", "fit"}:
                                from .tc_region_physical import interface_bands
                                bands = interface_bands(recognition, region.slots)
                                if not bands and variant == "interface":
                                    continue
                                regional["interfaces"] = bands
                                region.guides[-1]["interfaces"] = bands
                    except (AssertionError, RuntimeError) as error:
                        rejected.append({"candidate": name, "error": str(error)})
                        continue
                else:
                    columns = []
                    limit = max(8, math.ceil(math.sqrt(len(g.nodes))))
                    for column in layered_columns(g, nets, config.layout, fold=name == "layered-folded"):
                        if g.nodes[column[0]]["kind"] in ("cc_input", "cc_output"):
                            columns.append(column)
                        else:
                            columns.extend(column[i:i + limit] for i in range(0, len(column), limit))
                # Spacing feedback cannot reverse a row or reassemble a split
                # slice. Reject that variant before spending a routing attempt.
                if region is None and columns is None:
                    columns = compact_columns(g, count)
                slots = region.slots if region is not None else column_slots(columns)
                conflict = next(spacing_conflicts(g, recognition, slots), None)
                placement_time += time.perf_counter() - begin
                if conflict:
                    rejected.append({"candidate": name, "stage": "structure_preflight",
                                     "error": f"Invalid structure geometry: {conflict}"})
                    continue
                for attempt in range(config.layout.layout_feedback_iterations):
                    trace = {
                        "rigid_regions": region is not None and not name.startswith("hierarchical-"),
                        "hierarchy_regions": name.startswith("hierarchical-"),
                    }
                    if regional:
                        trace["regional"] = regional
                    begin = time.perf_counter()
                    try:
                        pos, wires = route_channels(
                            g, count, columns=columns, floorplan=region, config=config, net_info=nets,
                            feedback=attempt, trace=trace,
                        )
                        candidates.append(evaluate(name, pos, wires, trace, time.perf_counter() - begin))
                        break
                    except (AssertionError, RuntimeError) as error:
                        action, region = recover(name, attempt, error, region)
                        if action == "next_plan":
                            break
            channel_choices = sorted(
                (c for c in candidates if c.name != "maze"), key=lambda c: (c.score, c.name))
            if channel_choices and config.effort != "fast" and not channel_choices[0].trace.get("rigid_regions"):
                base = channel_choices[0]
                columns = refine_columns(g, nets, base.trace["columns"], base.positions, config.layout)
                if columns:
                    trace = {}
                    begin = time.perf_counter()
                    try:
                        pos, wires = route_channels(g, columns=columns, config=config, net_info=nets, trace=trace)
                        local = evaluate(f"{base.name}+swap", pos, wires, trace, time.perf_counter() - begin)
                        candidates.append(local)
                        channel_choices = sorted([*channel_choices, local], key=lambda c: (c.score, c.name))
                    except (AssertionError, RuntimeError) as error:
                        rejected.append({"candidate": f"{base.name}+swap", "error": str(error)})
            refine = channel_choices[:1 + (config.layout.placement_iterations >= 4)]
            for candidate in channel_choices:
                if "regional" in candidate.trace and candidate not in refine:
                    refine.append(candidate)
            for choice in (refine if config.effort != "fast" else ()):
                begin = time.perf_counter()
                try:
                    trace = dict(choice.trace)
                    if "regional" in trace:
                        trace["regional"] = dict(trace["regional"])
                    refined = refine_channel_wires(g, choice.positions, choice.circuit["wires"], nets, config,
                                                   regional=trace.get("regional"))
                    if refined != choice.circuit["wires"]:
                        if "regional" in trace:
                            trace["global_routes"] = {
                                **trace["global_routes"],
                                **{net: {"shortcut": True} for net in trace["regional"]["channel_shortcuts"]},
                                **{net: {"local_maze": True} for net in trace["regional"]["maze_accepted"]},
                            }
                        candidates.append(evaluate(f"{choice.name}+refine", choice.positions, refined,
                                                   trace, time.perf_counter() - begin))
                except (AssertionError, RuntimeError) as error:
                    rejected.append({"candidate": f"{choice.name}+refine", "error": str(error)})
            requested["placement_seconds"] = placement_time
            if automatic and candidates and config.effort != "fast" and config.hierarchy.local_fallback:
                from .tc_region_physical import refine_units
                base = min(candidates, key=lambda c: (c.score, c.name))
                if "regional" in base.trace:
                    refine_units(g, recognition, config, base, evaluate, candidates,
                                 requested.setdefault("unit_trials", []))

    try:
        generate()
    except PhaseTimeout as error:
        # All previously evaluated boards remain eligible for strict readback.
        rejected.append({"candidate": layout, "stage": "search", "error": str(error),
                         "code": "budget", "action": "verify_existing" if candidates else "end_search"})
    if (automatic and candidates and config.hierarchy.local_fallback
            and config.effort != "fast"):
        from .tc_local_portfolio import apply_local_portfolio

        base = min(candidates, key=lambda candidate: (
            candidate.metrics.get("mandatory_invariant_failures", 0),
            candidate.score, candidate.name,
        ))
        try:
            refined, local_trace = apply_local_portfolio(
                g, recognition, config, base, evaluate,
            )
            requested["local_portfolio"] = local_trace
            if refined is not base:
                candidates.append(refined)
        except PhaseTimeout as error:
            requested["local_portfolio"] = {
                "enabled": True,
                "backbone": base.name,
                "selected": base.name,
                "attempts": [],
                "local_fallbacks": 0,
                "whole_circuit_fallbacks": 0,
                "reason": str(error),
            }
    requested["candidates"] = [
        {"name": c.name, "score": c.score, "bounds": [c.metrics["width"], c.metrics["height"]],
         "wire_crossings": c.metrics["wire_crossings"], "positions": c.positions,
         **({"regional": c.trace["regional"]} if "regional" in c.trace else {})}
        for c in candidates
    ]
    if custom_id is None:
        digest = hashlib.sha256(g.name.encode("utf-8")).digest()
        custom_id = int.from_bytes(digest[:8], "little") & ((1 << 62) - 1)
    hdr = build_custom_component_header(
        custom_id=custom_id,
        description=description or f"Generated by verilog2tc from module {g.name}",
    )

    def verify_export(chosen, blob, parsed, logical, geometry, canvas):
        """Keep the interface board available for feedback until final acceptance."""
        from .tc_congestion import analyze_congestion, congestion_summary
        congestion = congestion_summary(analyze_congestion(g, parsed, geometry=geometry))
        interface_board = None
        if target == "foundry":
            from .tc_pin_map import check_pin_access
            canvas["pin_access"] = check_pin_access(parsed["components"], geometry.footprints)
        logical_board = {**parsed, "components": logical}
        if target == "architecture":
            interface_board = logical_board
            devices = [test_device(c, keep_pin=True) for c in parsed["components"]]
            blob = serialize_circuit_v16(hdr, devices, parsed["wires"])
            parsed = decode_ram(parse_circuit_bytes(blob, legacy_fallback=False))
            if extreme:
                _, geometry = read_architecture(g, parsed, ignore_bodies=True)
            else:
                _, geometry = read_architecture(g, parsed)
            logical = layout_components(g, parsed["components"])
            logical_board = {**parsed, "components": logical}
            geometry = replace(geometry, footprints=[
                layout_footprint(c["kind"], c["pos"], c["rot"]) for c in logical
            ])
        metrics = evaluate_layout(logical_board, g, geometry, nets, chosen.trace.get("channels"))
        if recognition:
            metrics["semantic"] = measure_semantic(recognition, logical_board, geometry)
            metrics["mandatory_invariant_failures"] = metrics["semantic"]["mandatory_invariant_failures"]
            metrics["semantic_score"] = semantic_cost(metrics["semantic"])
        if layout == "constructive":
            from .tc_layout_metrics import evaluate_schematic
            from .tc_routing_skeleton import measure_logical_bus_tracks
            measure_logical_bus_tracks(chosen.trace["constructive"]["tracks"], geometry)
            metrics["schematic"] = evaluate_schematic(logical_board, recognition, chosen.trace["constructive"])
        if metrics.get("mandatory_invariant_failures"):
            raise ValueError("Readback violates mandatory structure geometry")
        if not config.placement.allow_rotations and any(c["rot"] for c in parsed["components"]):
            raise ValueError("Readback contains a disabled component rotation")
        metrics.update(congestion=congestion, area=canvas["area"])
        count = len(parsed["components"]) + 2*sum(c["kind"] == "sram" for c in parsed["components"])
        metrics["score"] = candidate_cost(metrics, config, count)
        return blob, parsed, logical_board, geometry, metrics, interface_board

    for chosen in _select_candidates(candidates, layout):
        try:
            tc_comps = physical_components(chosen.circuit["components"])
            pin_points = set()
            for component in tc_comps:
                shape = footprint(component["kind"], component["pos"], component["rot"])
                pin_points.update(shape.inputs)
                pin_points.update(shape.outputs)
            wires = (chosen.circuit["wires"] if chosen.trace.get("shortcuts")
                     else cleanup_wires(chosen.circuit["wires"], pin_points))
            tc_comps, wires, workshop = center_candidate(tc_comps, wires)
            if locked_pins is not None:
                from .tc_pin_map import lock_slots, verify_slots
                tc_comps, wires, workshop = lock_slots(
                    g, locked_pins, tc_comps, wires, workshop, config, nets, chosen.trace.get("pcl"))
            blob = serialize_circuit_v16(hdr, tc_comps, wires)
            if locked_pins is not None:
                verify_slots(blob, locked_pins, workshop)
            parsed = decode_ram(parse_circuit_bytes(blob, legacy_fallback=False))
            geometry = validate_layout(g, parsed, ignore_bodies=extreme)
            if target == "foundry":
                check_canvas(parsed["components"], parsed["wires"], shapes=geometry.footprints)
            logical = layout_components(g, parsed["components"])
            geometry = replace(geometry, footprints=[
                layout_footprint(c["kind"], c["pos"], c["rot"]) for c in logical
            ])
            if layout == "constructive":
                from .tc_layout_invariants import validate_schematic
                constraints = chosen.trace["constructive"]
                validate_schematic(g, recognition, logical, geometry.footprints,
                                   (constraints["input_gap"], constraints["output_gap"]))
            if layout in {"blackbox", "blackbox-extreme"}:
                from .tc_blackbox import check_boundary
                check_boundary(logical, geometry.footprints, parsed["wires"])
            if layout == "topology" and chosen.trace.get("topology") is not None:
                from .tc_layout_invariants import check_port_boundaries
                check_port_boundaries(logical, geometry.footprints, gaps=(2, 2))
            chosen = replace(chosen, trace=deepcopy(chosen.trace))
            translate_guides(chosen.trace, workshop["offset"])
            verified_export = verify_export(chosen, blob, parsed, logical, geometry, workshop)
        except (ValueError, AssertionError, RuntimeError) as error:
            rejected.append({"candidate": chosen.name, "stage": "export",
                             "code": failure_code(error, "export"), "error": str(error)})
        else:
            break
    else:
        raise RoutingFailure(f"No legal complete layout for {g.name}: {rejected}")
    if "constructive" in requested:
        requested["constructive"].update(chosen.trace["constructive"])
        dx, dy = workshop["offset"]
        for decision in requested["constructive"]["decisions"]:
            x, y = decision["selected_position"]
            decision["selected_position"] = x+dx, y+dy
    if topology_feedback:
        baseline_layout = chosen.name
        feedback_started = time.perf_counter()
        stable_signature = hashlib.sha256(json.dumps(
            [parsed["components"], parsed["wires"]], sort_keys=True,
        ).encode()).hexdigest()
        if automatic and config.effort == "fast":
            # A fast regional layout must not start an extra maze search.
            feedback = {"selected": "stable", "status": "not_triggered",
                        "reason": "fast_auto_no_extra_routing", "candidate_accepted": False,
                        "board_trials": 0, "astar_expansions": 0, "stages": []}
        elif layout in {"topology", "semantic", "channels"}:
            from .tc_adaptive_topology import select_adaptive_board

            baseline_cost = verified_export[4]["score"]
            feedback = {}
            try:
                alternative, feedback = select_adaptive_board(g, parsed, config)
                if feedback["candidate_accepted"]:
                    parts, routes, proposed = center_candidate(alternative["components"], alternative["wires"])
                    data = serialize_circuit_v16(hdr, parts, routes)
                    final = decode_ram(parse_circuit_bytes(data, legacy_fallback=False))
                    verified = validate_layout(g, final)
                    if target == "foundry":
                        check_canvas(final["components"], final["wires"], shapes=verified.footprints)
                    final_components = layout_components(g, final["components"])
                    positions = {i: c["pos"] for i, c in enumerate(final_components)}
                    orientation = {i: c["rot"] for i, c in enumerate(final_components)}
                    base_trace = deepcopy(chosen.trace)
                    candidate = evaluate("topology-feedback", positions, final["wires"],
                                         deepcopy(base_trace), time.perf_counter() - started,
                                         rotations=orientation)
                    translate_guides(candidate.trace, proposed["offset"])
                    proposal = verify_export(candidate, data, final, final_components, verified, proposed)
                    feedback["proposal_cost"] = proposal[4]["score"]
                    if feedback["proposal_cost"] < baseline_cost:
                        final_board = {
                            "components": final_components,
                            "wires": final["wires"],
                        }
                        physical_routing = _physical_routing_report(
                            g, recognition, final_board, candidate.trace,
                        )
                        candidate.trace["base_plan"] = {
                            key: deepcopy(base_trace[key])
                            for key in ("channels", "floorplan", "regional",
                                        "topology", "constructive")
                            if key in base_trace
                        }
                        # Top-level routing geometry now describes the accepted
                        # readback board; the original plan remains separately
                        # available under base_plan.
                        candidate.trace["channels"] = []
                        candidate.trace["physical_routing"] = physical_routing
                        candidate.trace["routing_skeleton"] = physical_routing["skeleton"]
                        candidate.trace["actual_wire_tracks"] = physical_routing["actual_wire_tracks"]
                        feedback["final_geometry"] = physical_routing
                        feedback["optimization_stages"] = [
                            stage["stage"] for stage in feedback.get("stages", ())
                        ]
                        requested["candidates"].append({
                            "name": candidate.name,
                            "score": proposal[4]["score"],
                            "bounds": [proposal[4]["width"], proposal[4]["height"]],
                            "wire_crossings": proposal[4]["wire_crossings"],
                            "positions": positions,
                            "actual_routing": True,
                        })
                        verified_export = proposal
                        workshop = proposed
                        blob, parsed, geometry, chosen = data, final, verified, candidate
                        logical, tc_comps, wires = final_components, parsed["components"], parsed["wires"]
                    else:
                        feedback.update(fallback_code="quality",
                                        fallback_reason="No improvement under configured readback objective")
            except (ValueError, AssertionError, RuntimeError, KeyError, PhaseTimeout) as error:
                feedback.update(fallback_code=failure_code(error, "export"), fallback_reason=str(error))
            if "fallback_code" in feedback:
                rejected.append({"candidate": "topology-feedback", "stage": "feedback",
                                 "code": feedback["fallback_code"], "error": feedback["fallback_reason"]})
                feedback.update(status="stable_retained", selected="stable", candidate_accepted=False)
                if "congestion_before" in feedback:
                    from .tc_congestion import congestion_delta
                    before = feedback["congestion_before"]
                    feedback.update(congestion_after=before, congestion_delta=congestion_delta(before, before),
                                    selected_metrics=feedback.get("baseline_metrics"))
            feedback.update(baseline_cost=baseline_cost, selected_cost=verified_export[4]["score"])
            feedback.update(stable_board_signature=stable_signature,
                        stable_seconds=feedback_started-started,
                        candidate_seconds=time.perf_counter()-feedback_started)
        else:
            feedback = {
                "selected": "stable", "status": "not_triggered",
                "reason": "backend_has_no_physical_feedback_adapter",
            }
        feedback["baseline_layout"] = baseline_layout
        requested["adaptive_topology"] = feedback
    if verbose:
        print(f"  [layout] {config.layout.style}: {chosen.name}, crossings={geometry.crossings}")
        if topology_feedback:
            feedback = requested["adaptive_topology"]
            print(f"  [topology-feedback] {feedback['status']} · {feedback['selected']}")
    w_box, h_box = workshop["width"], workshop["height"]
    blob, parsed, logical_board, geometry, metrics, interface_board = verified_export
    if target == "architecture":
        requested["interface_board"] = interface_board
    requested["recognition"] = recognition
    metrics.update(target=target, canvas=workshop, width=w_box, height=h_box, area=w_box*h_box)
    if extreme:
        from .tc_blackbox import body_contacts
        metrics["body_contacts"] = body_contacts(parsed)
        metrics["ignore_component_bodies"] = True
    if target == "foundry":
        metrics["workshop"] = workshop
    metrics["routing_seconds"] = time.perf_counter() - started
    metrics["layout_seconds"] = requested.get("placement_seconds")
    requested.update(board=parsed, logical_board=logical_board, nets=nets, trace=chosen.trace, geometry=geometry,
                     selected=chosen.name, metrics=metrics)
    return blob, {
        "target": target, "canvas": workshop,
        **({"workshop": workshop} if target == "foundry" else {}),
        "components": len(tc_comps) + 2*sum(c["kind"] == "sram" for c in tc_comps),
        "wires": len(wires),
        "width": w_box,
        "height": h_box,
        "area": w_box * h_box,
        "bytes": len(blob),
        "custom_id": custom_id,
        "layout": chosen.name,
        "layout_metrics": metrics,
        **({"local_portfolio": requested["local_portfolio"]}
           if "local_portfolio" in requested else {}),
        **({"adaptive_topology": requested["adaptive_topology"]} if topology_feedback else {}),
    }
