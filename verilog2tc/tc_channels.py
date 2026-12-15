"""Layered component placement with dedicated horizontal and vertical tracks."""

from bisect import bisect_left, insort
from collections import Counter, defaultdict
from dataclasses import dataclass
from statistics import median
from typing import TYPE_CHECKING

from .tc_search_budget import checkpoint, timed
from .tc_ir import TCNetlist
from .tc_layout_config import LayoutConfig
from .tc_place import place_compact_grid
from .tc_primitives import PIN_LAYOUT
from .tc_topology import Net, bus_groups, instance_path

if TYPE_CHECKING:
    from .tc_floorplan import Floorplan


@dataclass(frozen=True)
class Terminal:
    node: int
    column: int
    row: int
    dx: int
    dy: int


class Tracks:
    def __init__(self):
        self.lanes: list[list[tuple[int, int]]] = []

    def available(self, lo: int, hi: int, first: int = 0) -> int:
        for index in range(first, len(self.lanes)):
            lane = self.lanes[index]
            offset = bisect_left(lane, (lo,))
            if (offset == 0 or lane[offset - 1][1] < lo) and (offset == len(lane) or hi < lane[offset][0]):
                return index
        return len(self.lanes)

    def reserve(self, index: int, lo: int, hi: int):
        if index == len(self.lanes):
            self.lanes.append([])
        insort(self.lanes[index], (lo, hi))


def _equalize(values: list[int], constraints: list[list[int]]) -> list[int]:
    """Propagate minimum separation across equality classes."""
    parent = list(range(len(values)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for group in constraints:
        for a, b in zip(group, group[1:]):
            parent[root(b)] = root(a)
    maximum = defaultdict(int)
    for i, value in enumerate(values):
        maximum[root(i)] = max(maximum[root(i)], value)
    return [maximum[root(i)] for i in range(len(values))]


def compact_columns(graph, cols_target):
    initial = place_compact_grid(graph, cols_target=cols_target, pitch_y=8)
    by_x = defaultdict(list)
    for node, (x, y) in initial.items():
        by_x[x].append((y, node))
    return [[node for _, node in sorted(by_x[x])] for x in sorted(by_x)]


def column_slots(columns):
    height = max(map(len, columns), default=0)
    return {
        node: (column, row + (height - len(nodes)) // 2)
        for column, nodes in enumerate(columns)
        for row, node in enumerate(nodes)
    }


@timed("routing")
def route_channels(
    graph: TCNetlist, cols_target: int | None = None,
    *, columns: list[list[int]] | None = None, config: LayoutConfig | None = None,
    net_info: dict[int, Net] | None = None, feedback: int = 0, trace: dict | None = None,
    floorplan: "Floorplan | None" = None,
) -> tuple[dict[int, tuple[int, int]], list[dict]]:
    """Place I/O in the outer columns and connect nets through interleaved channels."""
    if floorplan is not None:
        by_column = defaultdict(list)
        for node, (column,row) in floorplan.slots.items():
            by_column[column].append((row,node))
        columns = [[node for _,node in sorted(by_column[i])] for i in sorted(by_column)]
    if columns is None:
        columns = compact_columns(graph, cols_target)
    height = (max(y for _,y in floorplan.slots.values()) + 1 if floorplan is not None
              else max(map(len, columns), default=0))
    if height == 0:
        raise ValueError("Cannot route an empty circuit")
    pitch = max(config.routing.wire_spacing, config.geometry.wire_clearance) if config else 1
    row_pitch = max(8, 4 + config.layout.component_spacing) if config else 8
    pin_escape = max(4, 3 + config.layout.pin_clearance) if config else 4
    layer_gap = config.layout.layer_spacing if config else 1
    row_pitch += 2 * feedback
    pin_escape += feedback
    layer_gap += feedback
    slots = floorplan.slots if floorplan is not None else column_slots(columns)
    if config:
        from .tc_region_physical import check_grid
        check_grid(slots, config, feedback)
    from .tc_ram import port_offsets
    slots = dict(slots)
    offsets = defaultdict(int)
    memories = []
    memory_rows = defaultdict(int)
    for node in graph.nodes:
        if node["kind"] not in ("sram", "sram_bank"):
            continue
        owner = node["id"]
        column, row = slots[owner]
        memories.append((column, row))
        extra = 0
        if node["kind"] == "sram_bank":
            _, reads, writes = node["settings"][:3]
            extra = max(0, 2 * reads + 3 * writes - 5)
            for index, dy in enumerate(port_offsets(reads, writes), 1):
                slots[owner + index] = (column, row)
                offsets[owner + index] = dy
        memory_rows[row] = max(memory_rows[row], 17 + extra)
    escapes = [pin_escape] * len(columns)
    for column, _ in memories:
        escapes[column] = pin_escape + 13
    from .tc_pin_map import pin_plan
    interface = pin_plan(graph)
    external = interface.specs if interface else {}
    terminals = defaultdict(list)
    drivers = {}
    for node in graph.nodes:
        nid, kind = node["id"], node["kind"]
        column, row = slots[nid]
        if nid in external:
            # Reserve independent terminal columns before band assignment.
            column = -1 if kind == "cc_input" else len(columns)
            row = max(0, min(height-1, height//2 + interface.rows[nid]//row_pitch))
        inputs, output = PIN_LAYOUT[kind]
        for source, (dx, dy) in zip(node["inputs"], inputs, strict=True):
            terminals[source].append(Terminal(nid, column, row, dx, dy + offsets[nid]))
        if kind not in ("cc_output", "sram_bank", "sram_write"):
            driver = drivers[nid] = Terminal(nid, column, row, output[0], output[1] + offsets[nid])
            terminals[nid].append(driver)
    nets = {net: pins for net, pins in terminals.items() if len(pins) > 1}
    logical_buses = {}
    if floorplan is not None:
        for guide in floorplan.guides:
            if guide["kind"] == "routing_skeleton":
                logical_buses.update(guide.get("logical_buses", {}))
    # Planning inputs belong to the floorplan, independent of debug capture.
    regional = next((guide for guide in floorplan.guides if guide["kind"] == "regional_bands"),
                    {}) if floorplan else {}
    interfaces = regional.get("interfaces", {})
    control = set(regional.get("control_nets", ()))
    feedback_nets = set(regional.get("feedback_nets", ()))
    ordered_nets = {net for members in logical_buses.values() for _, net in members}
    straight = {}
    if floorplan:
        for net, pins in list(nets.items()):
            if len(pins) != 2 or net in ordered_nets:
                continue
            driver = drivers[net]
            sink = next(pin for pin in pins if pin != driver)
            if (sink.node not in external and driver.node not in external
                    and sink.column == driver.column + 1 and sink.row == driver.row
                    and sink.dy == driver.dy and driver.dx > 0 and sink.dx < 0):
                straight[net] = driver, sink
                del nets[net]

    # Allocate horizontal tracks between component rows. Different nets can
    # share tracks when their column spans do not touch.
    bands = [Tracks() for _ in range(height + 1)]
    horizontal = {}
    groups = bus_groups(net_info) if net_info else {}
    # Native multi-bit nets stay atomic, even when a logical bus spans several.
    groups = logical_buses | groups
    membership = {}
    for name, bits in groups.items():
        for index, net in bits:
            membership.setdefault(net, (name, index))
    group_rank = {name: max(net_info[net].priority for _, net in bits)
                  for name, bits in groups.items()}
    last_lane = {}

    def ordering(item):
        net, pins = item
        if net in membership:
            name, index = membership[net]
            return -group_rank[name], 0, name, index, net
        return -(net_info[net].priority if net_info else 0), 1, "", -len(pins), net

    for net, pins in sorted(nets.items(), key=ordering):
        checkpoint()
        left = min(pin.column for pin in pins)
        right = max(pin.column for pin in pins)
        preferred = median([pin.row + 0.5 for pin in pins])
        info = net_info[net] if net_info else None
        if info and config and config.layout.style != "compact":
            if info.feedback or net in feedback_nets:
                preferred = max(p.row for p in pins) + 1
            elif net in control or info.role in ("CLOCK", "RESET", "ENABLE", "CONTROL"):
                preferred = min(p.row for p in pins)
        choices = []
        bus = membership.get(net, (None, 0))[0]
        previous = last_lane.get(bus)
        possible_bands = (previous[0],) if previous is not None else range(len(bands))
        for band in possible_bands:
            if band % 64 == 0:
                checkpoint()
            tracks = bands[band]
            lane = tracks.available(left, right, previous[1] + 1 if previous else 0)
            # Balance local wire length against congestion from previous nets.
            cost = 2 * abs(band - preferred) + (len(tracks.lanes) + lane) * (1 + feedback)
            if net in interfaces and bus is None and net not in control and net not in feedback_nets:
                # Pin access is softer than the two-sided median distance.
                cost += 1.5 * abs(band - interfaces[net])
            choices.append((cost, lane, band))
        _, lane, band = min(choices)
        bands[band].reserve(lane, left, right)
        horizontal[net] = (band, lane)
        if bus is not None:
            last_lane[bus] = band, lane

    min_rows = [row_pitch + memory_rows.get(i, 0) + len(bands[i+1].lanes)*pitch
                for i in range(height)]
    if floorplan:
        for i in range(height):
            min_rows[i] += floorplan.row_gaps.get(i, 0)
        min_rows = _equalize(min_rows, floorplan.equidistant_y)
    row_y = []
    band_y = []
    cursor = 0
    for i, band in enumerate(bands):
        band_y.append(cursor)
        cursor += len(band.lanes) * pitch
        row_y.append(cursor + (memory_rows[i] - 3 if i in memory_rows else 3))
        if i < height:
            cursor += min_rows[i] - len(bands[i+1].lanes)*pitch

    # Each side of a component column has its own vertical tracks. The
    # horizontal pin escapes never run through a component or an opposite side.
    vertical = [(Tracks(), Tracks()) for _ in columns]
    rails = {}
    demands = defaultdict(list)
    for net, pins in nets.items():
        band, lane = horizontal[net]
        trunk_y = band_y[band] + lane * pitch
        for pin in pins:
            if pin.node in external:
                continue
            side = int(pin.dx > 0)
            y = row_y[pin.row] + pin.dy
            lo, hi = sorted((y, trunk_y))
            demands[pin.column, side].append((lo, hi, net, pin.node, pin.dy, y, trunk_y, pin))
    for (column, side), requests in sorted(demands.items()):
        tracks = vertical[column][side]
        for lo, hi, _, _, _, y, trunk_y, pin in sorted(requests, key=lambda request: request[:-1]):
            lane = tracks.available(lo, hi)
            tracks.reserve(lane, lo, hi)
            rails[pin] = (lane, y, trunk_y)

    column_x = []
    left_space = [escapes[i] + len(left.lanes)*pitch for i, (left, _) in enumerate(vertical)]
    right_space = [escapes[i] + len(right.lanes)*pitch + layer_gap - 1
                   for i, (_, right) in enumerate(vertical)]
    if floorplan:
        right_space = [space + floorplan.column_gaps.get(i,0) for i,space in enumerate(right_space)]
        left_space = _equalize(left_space, floorplan.equidistant_x)
        right_space = _equalize(right_space, floorplan.equidistant_x)
    cursor = 0
    previous_module = ()
    for i, nodes in enumerate(columns):
        if config and config.layout.style == "hierarchical" and config.layout.preserve_hierarchy:
            paths = Counter(instance_path(graph, nid)[:1] for nid in nodes if instance_path(graph, nid))
            module = paths.most_common(1)[0][0] if paths else ()
            if previous_module != module and column_x:
                cursor += config.layout.module_spacing
            previous_module = module
        column_x.append(cursor + left_space[i])
        cursor += left_space[i] + right_space[i]

    x_offset = (column_x[0] + column_x[-1]) // 2
    y_offset = (row_y[0] + row_y[height - 1]) // 2
    positions = {
        node: (column_x[column] - x_offset, row_y[row] + offsets[node] - y_offset)
        for node, (column, row) in slots.items()
    }
    multi_side = interface and interface.extended
    if multi_side:
        interface.place(positions)
        # Expose both ends of each external track beyond the internal rails.
        track_edges = {
            "input": min(column_x[c]-left_space[c] for c in range(len(columns))) - x_offset,
            "output": max(column_x[c]+right_space[c] for c in range(len(columns))) - x_offset,
        }
    elif interface:
        # Keep horizontal escapes clear of other I/O joins. Select the
        # subcell before any wires are drawn; every row retains its slot.
        joins_by_side = defaultdict(set)
        for net, pins in nets.items():
            band, lane = horizontal[net]
            for pin in pins:
                if pin.node in external:
                    joins_by_side[pin.column].add(band_y[band] + lane*pitch - y_offset)
        edges = {}
        internal = {col for node, (col, _) in slots.items() if node not in external}
        for side, col, sign in (("input", -1, -1), ("output", len(columns), 1)):
            members = [i for i in external if external[i]["direction"] == side]
            # Leave the full internal channel field intact.
            edge = (min((column_x[c]-left_space[c] for c in internal), default=x_offset)
                    if sign < 0 else max((column_x[c]+right_space[c] for c in internal), default=x_offset))
            edges[side] = edge-x_offset + sign * (max(0,len(members)-1)*pitch + pin_escape)
        for origin in range(0, 2*len(external)+9):
            shift = (origin+1)//2 * (-1 if origin%2 else 1)
            adjust = {}
            for i, spec in external.items():
                side = -1 if spec["direction"] == "input" else len(columns)
                delta = next((k for k in range(4)
                              if interface.rows[i]+shift+k not in joins_by_side[side]), None)
                if delta is None:
                    break
                adjust[i] = delta
            else:
                break
        else:
            raise AssertionError("No free channel escape within assigned pin rows")
        interface.place(positions, limits=(edges["input"], edges["output"]),
                        y_origin=shift, row_adjust=adjust)
        for side, sign in (("input", -1), ("output", 1)):
            group = [i for i in external if external[i]["direction"] == side]
            if not group:
                continue
            # Each external rail belongs to one port. Its entire span is
            # outside the core, so internal tracks never need a second route.
            boundary = min(sign*positions[i][0] for i in group)
            for j, i in enumerate(sorted(group, key=positions.get)):
                rails[i] = sign * (boundary - pin_escape - j*pitch)
    wires = []
    for net, (driver,sink) in straight.items():
        points = [(positions[p.node][0]+p.dx, positions[p.node][1]+p.dy-offsets[p.node]) for p in (driver,sink)]
        bits = graph.out_width(net)
        wires.append(dict(net_id=net, color=4 if bits == 1 else 6 if bits == 32 else 2,
                          comment="", start=points[0], end=points[1], points=points))
    for net, pins in nets.items():
        segments = []
        joins = []
        for pin in pins:
            cx, cy = positions[pin.node]
            if pin.node in external:
                if multi_side:
                    band, lane = horizontal[net]
                    joins.append((track_edges[external[pin.node]["direction"]],
                                  band_y[band]+lane*pitch-y_offset))
                    continue
                band, lane = horizontal[net]
                x, y, trunk_y = rails[pin.node], cy+y_offset, band_y[band]+lane*pitch
            else:
                lane, y, trunk_y = rails[pin]
                rail_offset = escapes[pin.column] + lane * pitch
                x = cx + (rail_offset if pin.dx > 0 else -rail_offset)
            corner = (x, y - y_offset)
            join = (x, trunk_y - y_offset)
            segments.append(((cx + pin.dx, y - y_offset), corner))
            segments.append((corner, join))
            joins.append(join)
        joins.sort()
        segments.extend(zip(joins, joins[1:]))
        bits = graph.nodes[net]["out_bits"]
        color = 4 if bits == 1 else 6 if bits == 32 else 2
        for start, end in segments:
            wires.append(dict(net_id=net, color=color, comment="", start=start, end=end,
                              points=[start, end]))

    if trace is not None:
        trace["channels"] = [
            {"direction": "horizontal", "origin": band_y[i] - y_offset, "pitch": pitch,
             "tracks": band.lanes} for i, band in enumerate(bands) if band.lanes
        ] + [
            {"direction": "vertical",
             "origin": column_x[col] - x_offset + (escapes[col] if side else -escapes[col]),
             "pitch": pitch if side else -pitch,
             "tracks": [[(lo - y_offset, hi - y_offset) for lo, hi in lane] for lane in tracks.lanes]}
            for col, pair in enumerate(vertical)
            for side, tracks in enumerate(pair) if tracks.lanes
        ]
        trace["columns"] = columns
        trace["bus_groups"] = groups
        trace["global_routes"] = {
            net: {"band": band, "track": lane, "y": band_y[band] + lane * pitch - y_offset}
            for net, (band, lane) in horizontal.items()
        }
        trace["global_routes"].update({net: {"direct": True} for net in straight})
    if multi_side:
        wires = _attach_ports(graph, positions, wires, nets, external, net_info, config, pin_escape)
        if trace is not None:
            trace["pin_routing"] = "maze"
    return positions, wires


def _attach_ports(graph, positions, wires, terminals, external, net_info, config, escape):
    """Retain complete channel trees, connecting only their missing I/O branches."""
    from .tc_route import MazeRouter
    router = MazeRouter(graph, positions, pad=escape+4, config=config, nets=net_info)
    if config:
        router.expansion_limit = config.optimization.routing_search_budget * max(1, len(external))
    router.quick_escape = True
    router.heuristic_weight = 2
    invalid = set()
    for wire in wires:
        net, points = wire["net_id"], wire["points"]
        if net in invalid or points[0] == points[-1]:
            continue
        if not router._can_commit(net, points):
            router._uncommit_net(net)
            invalid.add(net)
        else:
            router._commit_vertices(net, points)
    endpoints = defaultdict(list)
    for point, net in router.pin_net.items():
        endpoints[net].append(point)
    for net in sorted(invalid):
        pins = endpoints[net]
        if not router._route_net(net, pins[0], pins[1:]):
            raise AssertionError(f"Cannot repair obstructed channel {net}")
    for net, pins in terminals.items():
        if net in invalid:
            continue
        missing = [(positions[p.node][0]+p.dx, positions[p.node][1]+p.dy)
                   for p in pins if p.node in external]
        if not missing:
            continue
        if router.net_paths.get(net):
            source = router.net_paths[net][0][0]
        else:
            source, *missing = endpoints[net]
        if missing and not router._route_net(net, source, missing):
            raise AssertionError(f"Cannot attach exterior pin to channel {net}")
    return [dict(wire, net_id=net) for net in router.net_paths
            for wire in router.export_wires([net])]


@dataclass
class ReservedChannels:
    positions: dict
    wires: list
    trace: dict


def route_reserved(graph, config=None, *, recognition=None, skeleton_displacement=0):
    """Route a fixed macro floorplan for owned decoder pads and topology compaction."""
    from .tc_floorplan import schematic_plan, widen_schematic_channel
    from .tc_route import MazeRouter
    from .tc_routing_skeleton import reserve_schematic_tracks
    from .tc_structure import recognize

    config = config or LayoutConfig()
    recognition = recognition or recognize(graph)
    nets = recognition.nets
    plan = schematic_plan(graph, recognition, config)
    widening = None
    for attempt in range(2):
        positions = plan.seeds | plan.ports
        plan.tracks = reserve_schematic_tracks(
            graph, recognition, plan, displacement=skeleton_displacement, weights=config.routing.weights,
        )
        router = MazeRouter(graph, positions, pad=max(12, len(plan.tracks)*2+8),
                            config=config, nets=nets, tracks=plan.tracks)
        # The bundle already owns ordered lanes. Let local branches escape
        # before unrelated high-fanout nets occupy the remaining approaches.
        has_bundle = any(t.kind == "Logical Bus" for t in plan.tracks.values())
        ok, _ = router.route_all(config.routing.ripup_iterations,
                                 fanout_first=False if has_bundle else None)
        repaired = False
        if not ok and config.hierarchy.local_fallback:
            repaired = ok = router.repair_schematic_channels()
        if ok:
            break
        widened = None if attempt or not config.hierarchy.local_fallback else widen_schematic_channel(
            plan, positions, nets, router.failed_nets)
        if not widened:
            raise RuntimeError(f"Reserved channel routing failed for nets {router.failed_nets}")
        plan, _, widening = widened
        from .tc_pin_map import pin_plan
        if interface := pin_plan(graph):
            plan.bind_ports(interface, plan.seeds)
    refinement = router.refine_schematic_routes(
        min(config.layout.placement_iterations, config.routing.ripup_iterations))
    trace = {
        "regions": plan.debug_regions(), "internal_bounds": plan.core, "region_of": plan.region_of,
        "input_gap": plan.gaps[0], "output_gap": plan.gaps[1], "canvas_trials": plan.canvas_trials,
        "channel_repair": repaired, "widened_channel": widening,
        "route_refinement": refinement,
        "tracks": [t.report(router.guided_spans.get(n)) for n, t in plan.tracks.items()],
    }
    return ReservedChannels(positions, router.export_wires(), trace)
