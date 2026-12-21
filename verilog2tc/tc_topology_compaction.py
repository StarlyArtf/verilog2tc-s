"""Compact a schematic board by moving attachments and closing legal seams."""

import argparse
import hashlib
import json
from collections import defaultdict
from itertools import islice
from dataclasses import dataclass, replace
from pathlib import Path
from statistics import median

from .equivalence import verify_against_iverilog
from .structured_routing import draw_readback
from .tc_binary import build_custom_component_header, parse_circuit_bytes, serialize_circuit_v16
from .tc_channel_compaction import _occupied, _remapped, _rigid_groups, compact_channels
from .tc_config_resolver import ConfigResolver
from .tc_floorplan import schematic_plan
from .tc_geometry import IO_CELL_SIZE, cleanup_wires, footprint, layout_footprint
from .tc_layout_invariants import PORT_KINDS, footprint_bounds, port_order, validate_schematic
from .tc_route import MazeRouter, route_and_emit
from .tc_routing_readback import inspect_routes
from .tc_routing_skeleton import SchematicTrack, measure_logical_bus_tracks
from .tc_space_metrics import channel_usage, measure_space, reserved_cells
from .tc_validation import layout_components, physical_components, validate_layout
from .tech_map import map_yosys_to_tc
from .yosys_frontend import run_yosys_to_json


@dataclass
class Stage:
    board: dict
    context: dict
    tracks: list
    readback: object
    metrics: dict
    empty: dict
    channels: list
    net_lengths: dict

    def coordinates(self):
        return [c["pos"] for c in self.board["components"]]


def _header(board):
    return build_custom_component_header(board["custom_id"], board["description"], board["dependencies"])


def _checked(graph, recognition, board, context, tracks, required):
    # Validate the geometry that will actually be written, including removal
    # of redundant wire leaves. All candidates work on fresh board records.
    pins = {p for c in board["components"] for shape in [footprint(c["kind"], c["pos"], c["rot"])]
            for p in (*shape.inputs, *shape.outputs)}
    from .tc_wire_comments import annotate_flat
    wires = cleanup_wires(board["wires"], pins)
    if any(w.get("comment") for w in board["wires"]):
        annotate_flat(graph, board["components"], wires)
    board = parse_circuit_bytes(serialize_circuit_v16(_header(board), board["components"], wires),
                                legacy_fallback=False)
    from .tc_workshop import check_canvas
    geometry = validate_layout(graph, board)
    check_canvas(board["components"], board["wires"], shapes=geometry.footprints)
    components = layout_components(graph, board["components"])
    shapes = [layout_footprint(c["kind"], c["pos"], c["rot"]) for c in components]
    contract = None
    if context.get("unified_pin_access"):
        from .tc_macro_experiment import _read_placement
        from .tc_pin_access import replay_pin_access
        positions, rotations, labeled = _read_placement(graph, board)
        contract, _ = replay_pin_access(graph, positions, rotations, labeled)
    validate_schematic(graph, recognition, components, shapes,
                       (context["input_gap"], context["output_gap"]), pin_contract=contract)
    tracks = [{**track, "actual": next(iter(track["actual"]), None)} for track in tracks]
    measure_logical_bus_tracks(tracks, replace(geometry, footprints=shapes))
    tracks = [{**track, "actual": [track["actual"]] if track["actual"] else []} for track in tracks]
    if {track["net"] for track in tracks if track["kind"] == "Logical Bus" and track["actual"]} != required:
        raise ValueError("A retained logical bus trunk disappeared")
    by_id = {track["net"]: track for track in tracks}
    for members in recognition.logical_buses.values():
        guides = [by_id[net] for _, net in members if net in required]
        for a, b in zip(guides, guides[1:]):
            if a["preferred_direction"] != b["preferred_direction"] or a["lane"] >= b["lane"]:
                raise ValueError("Logical bus lane order changed")
    read = inspect_routes(graph, board, context)
    for track in tracks:
        info = read.nets[track["net"]]
        track.update(source=info["driver"], sinks=info["sinks"],
                     branch_access_points=info["junctions"], start=track["planned"][0], end=track["planned"][1])
    metrics, empty, channels, lengths = measure_space(graph, board, components, shapes, read, tracks)
    return Stage(board, context, tracks, read, metrics, empty, channels, lengths)


def _tracks(schematic):
    result = []
    for track in schematic["tracks"]:
        axis = int(track["direction"] == "vertical")
        result.append({
            **track, "preferred_direction": track["direction"], "channel": track["kind"],
            "planned": [track["start"], track["end"]], "lane": track["start"][1-axis],
            "actual": [track["actual"]] if track["actual"] else [],
            "source": track["start"], "sinks": [], "branch_access_points": [],
        })
    return result


def _attachment_layouts(graph, recognition, stage):
    positions = layout_components(graph, stage.board["components"])
    for members in recognition.logical_buses.values():
        drivers = [net for _, net in members]
        if not all(graph.nodes[n]["kind"] == "static_indexer" for n in drivers):
            continue
        sources = {graph.nodes[n]["inputs"][0] for n in drivers}
        if len(sources) != 1:
            continue
        source = sources.pop()
        origin = positions[source]["pos"]
        loads = [[positions[p.node]["pos"] for p in recognition.nets[n].sinks] for n in drivers]
        first_x = min(x for entry in loads for x, _ in entry)
        first_y = min(y for entry in loads for _, y in entry)
        # Use actual body and escape extents to size one compact stack.
        steps = []
        for node in drivers:
            kind = graph.nodes[node]["kind"]
            shape = footprint(kind, (0, 0), positions[node]["rot"])
            cells = reserved_cells([positions[node]], [shape])
            steps.append(max(y for _, y in cells)-min(y for _, y in cells)+2)
        spacing = max(steps)
        approaches = [t["actual"][0][0][1] for t in stage.tracks
                      if t["net"] in drivers and t["actual"] and t["preferred_direction"] == "horizontal"]
        top = min([first_y, *approaches]) - spacing - 1
        candidates = {
            "near_input": [(origin[0] + stage.context["input_gap"] + 7, origin[1] + i*spacing)
                           for i, _ in enumerate(drivers)],
            "near_mux": [(first_x, top-i*spacing) for i, _ in enumerate(drivers)],
            "per_mux_level": [(min(x for x, _ in pairs), top-i*spacing)
                              for i, pairs in enumerate(loads)],
        }
        for name, points in candidates.items():
            yield name, source, dict(zip(drivers, points, strict=True))
        # Complete only one transaction at a time. Existing independent
        # selector bundles can be compacted by the same pass on a later board.
        return
    for item in recognition.structures:
        if item.kind != "attach":
            continue
        node, anchor = item.nodes
        if any(node in group for group in _rigid_groups(recognition)):
            continue
        if not recognition.nets.get(node) or len(recognition.nets[node].sinks) != 1:
            continue
        c = positions[anchor]
        shape = layout_footprint(c["kind"], c["pos"], c["rot"])
        if item.hints.get("output_adapter"):
            from .tc_geometry import transform

            pin = graph.nodes[node]["inputs"].index(anchor)
            offset = layout_footprint(positions[node]["kind"], (0, 0), positions[node]["rot"]).inputs[pin]
            x, y = transform((3, 0), shape.output, c["rot"])
            yield "output_adapter", node, {node: (x-offset[0], y-offset[1])}
            continue
        load = recognition.nets[node].sinks[0]
        x,y = shape.inputs[load.index]
        auxiliary_shape = layout_footprint(positions[node]["kind"], (0,0), positions[node]["rot"])
        distance = max(p[0] for p in reserved_cells([positions[node]], [auxiliary_shape]))+2
        yield "single_consumer", node, {node: (x-distance, y)}


def _make_router(graph, recognition, board, tracks, config):
    components = layout_components(graph, board["components"])
    planned = {}
    for track in tracks:
        if track["kind"] != "Logical Bus" or not track["actual"]:
            continue
        a, b = track["actual"][0]
        vertical = track["preferred_direction"] == "vertical"
        axis = int(vertical)
        net = recognition.nets[track["net"]]
        planned[net.id] = SchematicTrack(
            net.id, track["kind"], vertical, a[1-axis], a[axis], b[axis],
            ((net.id, -1), *((p.node, p.index) for p in net.sinks)),
        )
    return MazeRouter(
        graph, {i: c["pos"] for i, c in enumerate(components)},
        pad=max(12, 2*len(tracks)+8), config=config, nets=recognition.nets,
        rotations={i: c["rot"] for i, c in enumerate(components)}, tracks=planned,
    )


def _moved_regions(graph, recognition, stage, board, moves):
    components = layout_components(graph, board["components"])
    shapes = [layout_footprint(c["kind"], c["pos"], c["rot"]) for c in components]
    gaps = stage.context["input_gap"], stage.context["output_gap"]
    if stage.context.get("unified_pin_access"):
        from .tc_geometry import check_geometry
        from .tc_layout_invariants import check_invariants, check_port_boundaries, mandatory_failures
        positions = {i: c["pos"] for i, c in enumerate(components)}
        if mandatory_failures(check_invariants(graph, recognition, positions)):
            raise ValueError("Move breaks rigid structure geometry")
        check_geometry(board["components"], [])
        check_port_boundaries(components, shapes, gaps=gaps)
    else:
        validate_schematic(graph, recognition, components, shapes, gaps)
    regions = dict(stage.context["regions"])
    for name in {stage.context["region_of"][n] for n in moves}:
        members = [node for node, region in stage.context["region_of"].items() if region == name]
        regions[name] = footprint_bounds(shapes[n] for n in members)
    regions = {name: box for name, box in regions.items() if box is not None}
    return {**stage.context, "regions": regions,
            "internal_bounds": footprint_bounds(s for c,s in zip(components,shapes,strict=True)
                                                if c["kind"] not in PORT_KINDS)}


def _reroute(graph, recognition, stage, moves, config, required, *, optimize=False):
    original = layout_components(graph, stage.board["components"])
    moved = [{**c, "pos": moves.get(n, c["pos"])} for n, c in enumerate(original)]
    board = {**stage.board, "components": physical_components(moved)}
    context = _moved_regions(graph, recognition, stage, board, moves)
    router = _make_router(graph, recognition, board, stage.tracks, config)
    if context.get("unified_pin_access"):
        router.expansion_limit = config.routing.search_budget
    disturbed = {net.id for net in recognition.nets.values()
                 if net.id in moves or any(p.node in moves for p in net.sinks)}
    # Preserve and seed entire unaffected networks. A footprint intersecting
    # an existing path adds just that path's net to the transaction.
    for net, wires in stage.readback.wires.items():
        if net in disturbed:
            continue
        for wire in wires:
            if not router._can_commit(net, wire["points"]):
                router._uncommit_net(net)
                disturbed.add(net)
                break
            router._commit_vertices(net, wire["points"])
        else:
            if net in router.tracks:
                track = router.tracks[net]
                router.guided_spans[net] = [track.point(track.start), track.point(track.end)]
    for net_id in sorted(disturbed, key=lambda n: (n not in router.tracks, -len(recognition.nets[n].sinks), n)):
        net = recognition.nets[net_id]
        source = router.footprints[net_id].output
        loads = [router.footprints[p.node].inputs[p.index] for p in net.sinks]
        if not router._route_net(net_id, source, loads):
            raise ValueError(f"Local router could not reconnect net {net_id}")
    refinement = None
    if optimize:
        # Reuse existing crossing-driven refinement, scoped to nets actually
        # participating in current crossings. Keep the original pass cap.
        hotspots = {n for pair in stage.readback.crossings.values() for n in pair}
        router.xmin, router.ymin, router.xmax, router.ymax = stage.empty["bounds"]
        refinement = router.refine_schematic_routes(
            min(config.layout.placement_iterations, config.routing.ripup_iterations),
            net_ids=hotspots,
        )
        disturbed.update(refinement["changed_nets"])
    tracks = []
    for track in stage.tracks:
        span = router.guided_spans.get(track["net"]) if track["kind"] == "Logical Bus" else (
            None if track["net"] in disturbed else next(iter(track["actual"]), None)
        )
        planned = span if track["kind"] == "Logical Bus" and span else track["planned"]
        tracks.append({**track, "planned": planned, "actual": [span] if span else []})
    board["wires"] = router.export_wires()
    result = _checked(graph, recognition, board, context, tracks, required)
    return result, {"affected_nets": sorted(disturbed), "refinement": refinement,
                    **({"routing_calls": len(disturbed), "astar_expansions": router.search_expansions}
                       if context.get("unified_pin_access") else {})}


def _axis_constraints(graph, recognition, stage, axis, spacing):
    components = layout_components(graph, stage.board["components"])
    shapes = [layout_footprint(c["kind"], c["pos"], c["rot"]) for c in components]
    rigid = _rigid_groups(recognition)
    critical = set(_occupied(axis, stage.board, components, shapes, stage.tracks, rigid))
    critical.update(c["pos"][axis] for c in components)
    # Footprint and escape projections are kept at their exact original
    # offsets within each rigid component or recognized rigid macro.
    frozen = set()
    for c, shape in zip(components, shapes, strict=True):
        cells = reserved_cells([c], [shape])
        values = [p[axis] for p in cells] + [c["pos"][axis]]
        frozen.update(range(min(values), max(values)))
    for nodes in rigid:
        values = [components[n]["pos"][axis] for n in nodes]
        frozen.update(range(min(values), max(values)))
    critical.update(frozen)
    critical.update(c+1 for c in frozen)
    if not critical:
        return stage.board, stage.context, stage.tracks, []
    edges = defaultdict(list)
    coordinates = sorted(critical)
    for a,b in zip(coordinates,coordinates[1:]):
        delta = b-a if a in frozen else min(b-a, spacing)
        edges[b].append((a, delta))
    if axis == 0:
        boundaries = []
        for kind in ("cc_input", "cc_output"):
            boundaries.append(footprint_bounds(s for c,s in zip(components,shapes,strict=True)
                                              if c["kind"] == kind))
        core = footprint_bounds(s for c,s in zip(components,shapes,strict=True) if c["kind"] not in PORT_KINDS)
        if core and boundaries[0]:
            edges[core[0]].append((boundaries[0][2],stage.context["input_gap"]))
        if core and boundaries[1]:
            edges[boundaries[1][0]].append((core[2],stage.context["output_gap"]))
    mapped = {coordinates[0]: coordinates[0]}
    for b in coordinates[1:]:
        mapped[b] = max(mapped[a]+delta for a,delta in edges[b])
    cuts = [(a, b, (b-a)-(mapped[b]-mapped[a])) for a,b in zip(coordinates,coordinates[1:])
            if b-a > mapped[b]-mapped[a]]

    def move(point):
        value = point[axis]
        adjusted = value - sum(min(removed, max(0,value-a-1)) for a, _, removed in cuts)
        return (adjusted, point[1]) if axis==0 else (point[0], adjusted)

    board, context, tracks = _remapped(move, stage.board, stage.context, stage.tracks)
    return board, context, tracks, [
        {"axis": "xy"[axis], "left": a, "right": b, "removed": removed}
        for a,b,removed in cuts
    ]


def compact_topology(graph, board, debug, config):
    """Return the five ablation stages from one routed physical netlist."""
    graph.validate_physical_widths()
    recognition = debug["recognition"]
    trace = debug["trace"]["schematic"]
    context = {**trace, "datapath": recognition.datapath, "region_of": dict(trace["region_of"])}
    tracks = _tracks(trace)
    required = {t["net"] for t in tracks if t["kind"]=="Logical Bus" and t["actual"]}
    baseline = _checked(graph, recognition, board, context, tracks, required)
    stages = {"baseline": baseline}
    # The exported board is centered to a single cell. Restore the planner's
    # original I/O grid phase on a working copy for phase-sensitive cuts.
    canvas = debug.get("metrics", {}).get("canvas", {})
    if "offset" in canvas and "pin_planning" not in canvas:
        dx, dy = (round(x / IO_CELL_SIZE) * IO_CELL_SIZE - x for x in canvas["offset"])
        if dx or dy:
            working = _remapped(lambda p: (p[0]+dx, p[1]+dy), board, context, tracks)
            try:
                baseline = _checked(graph, recognition, *working, required)
            except (AssertionError, ValueError, RuntimeError):
                # Near the canvas limits only the exported phase may fit.
                pass
    history = {"attachment": [], "channels": [], "constraints": [], "joint": {}}
    best = baseline
    candidate_score = None
    for name, source, moves in _attachment_layouts(graph, recognition, baseline):
        entry = {"variant": name, "moves": moves, "accepted": False}
        history["attachment"].append(entry)
        try:
            candidate, changes = _reroute(graph, recognition, baseline, moves, config, required)
        except (AssertionError, ValueError, RuntimeError) as error:
            entry["reason"] = str(error)
            continue
        m = candidate.metrics
        entry.update(changes, metrics=m, source_net_length=candidate.net_lengths.get(source, 0))
        score = (m["layout_area"], m["crossing_count"], m["total_wire_length"])
        if (m["layout_area"] >= baseline.metrics["layout_area"]
                or m["crossing_count"] > baseline.metrics["crossing_count"] + 4
                or candidate.net_lengths.get(source, 0) > baseline.net_lengths.get(source, 0)):
            entry["reason"] = "area, crossing or shared operand constraint"
            continue
        if candidate_score is None or score < candidate_score:
            candidate_score, best = score, candidate
            chosen = entry
    if best is not baseline:
        chosen["accepted"] = True
    stages["auxiliary_attachment"] = current = best

    def clearance(axis, lo, hi, circuit):
        demand = channel_usage(circuit, axis, lo, hi)
        neighboring = channel_usage(circuit, axis, lo-1, hi+1)
        # Keep approach slack at active neighboring rails. A straight wire
        # through the strip contributes one landing allowance to the seam.
        return 1 + min(2, neighboring["peak_parallel_segments"]) + bool(demand["perpendicular_segments"])

    compacted, cuts, meta, guides = compact_channels(
        graph, recognition, current.board, current.context, current.tracks, clearance_for=clearance,
    )
    current = _checked(graph, recognition, compacted, meta, guides, required)
    history["channels"] = cuts
    stages["channel_compaction"] = current

    for axis in (0,1):
        for spacing in (config.routing.wire_spacing, config.routing.wire_spacing+1):
            board, meta, guides, cuts = _axis_constraints(graph, recognition, current, axis, spacing)
            entry = {"axis": "xy"[axis], "minimum_spacing": spacing, "cuts": cuts, "accepted": False}
            history["constraints"].append(entry)
            if not cuts:
                break
            try:
                candidate = _checked(graph, recognition, board, meta, guides, required)
            except (AssertionError, ValueError) as error:
                entry["reason"] = str(error)
                continue
            if (candidate.metrics["layout_area"] < current.metrics["layout_area"]
                    and candidate.metrics["crossing_count"] <= current.metrics["crossing_count"]):
                current = candidate
                entry["accepted"] = True
                break
    stages["constraint_compaction"] = current

    try:
        candidate, changes = _reroute(graph, recognition, current, {}, config, required, optimize=True)
        history["joint"] = {**changes, "accepted": False, "candidate_metrics": candidate.metrics}
        a, b = current.metrics, candidate.metrics
        if (b["layout_area"] <= a["layout_area"] and b["crossing_count"] <= a["crossing_count"]
                and b["total_wire_length"] <= a["total_wire_length"]
                and (b["crossing_count"],b["total_wire_length"]) != (a["crossing_count"],a["total_wire_length"])):
            current = candidate
            history["joint"]["accepted"] = True
    except (AssertionError, ValueError, RuntimeError) as error:
        history["joint"] = {"accepted": False, "reason": str(error)}
    stages["final"] = current
    return stages, history


def _input_approaches(graph, recognition, stage, node):
    """Move along the edge, shifting only idle ports that block the approach."""
    components = layout_components(graph, stage.board["components"])
    inputs = port_order(components, "cc_input")
    x, original_y = components[node]["pos"]
    sinks = stage.readback.nets[node]["sinks"]
    target_rows = [sink["point"][1] for sink in sinks]
    target = min(max(original_y, min(target_rows)), max(target_rows))
    if target == original_y:
        return
    step = -1 if target < original_y else 1
    neighbors = inputs[:inputs.index(node)][::-1] if step < 0 else inputs[inputs.index(node)+1:]
    edge_top, edge_bottom = stage.empty["bounds"][1::2]
    offsets = {
        n: footprint_bounds([footprint(components[n]["kind"], (0, 0), components[n]["rot"])])[1::2]
        for n in inputs
    }
    for desired in range(target, original_y, -step):
        patch = {node: (x, desired)}
        previous, y = node, desired
        for neighbor in neighbors:
            nx, ny = components[neighbor]["pos"]
            top, bottom = offsets[neighbor]
            prev_top, prev_bottom = offsets[previous]
            if step < 0:
                limit = min(y + prev_top - bottom - 1, y//IO_CELL_SIZE*IO_CELL_SIZE - 1)
                adjusted = min(ny, limit)
            else:
                limit = max(y + prev_bottom - top + 1, (y//IO_CELL_SIZE+1)*IO_CELL_SIZE)
                adjusted = max(ny, limit)
            if adjusted == ny:
                break
            if (neighbor in recognition.nets or adjusted + top < edge_top
                    or adjusted + bottom > edge_bottom):
                patch = {}
                break
            patch[neighbor] = (nx, adjusted)
            previous, y = neighbor, adjusted
        if patch:
            yield patch


def refine_residual(graph, recognition, before, config):
    """Shorten shared selector input access without rearranging the control tree."""
    protected = {t["net"] for t in before.tracks if t["kind"] == "Logical Bus" and t["actual"]}
    source_nets = set()
    for members in recognition.logical_buses.values():
        driver_nodes = [graph.nodes[n] for _, n in members]
        if all(n["kind"] == "static_indexer" for n in driver_nodes):
            sources = {n["inputs"][0] for n in driver_nodes}
            if len(sources) == 1:
                source_nets.update(n for n in sources if graph.nodes[n]["kind"] == "cc_input")

    current = before
    report = {"candidates": [], "input_nets": {}}
    for source in sorted(source_nets):
        old_info = current.readback.nets[source]
        points = [old_info["driver"], *(sink["point"] for sink in old_info["sinks"])]
        span = sum(max(p[axis] for p in points)-min(p[axis] for p in points) for axis in (0,1))
        report["input_nets"][source] = {"pin_bounding_box_lower_bound": span,
                                        "original_length": current.net_lengths[source]}
        candidates = _input_approaches(graph, recognition, current, source)
        for moves in islice(candidates, config.layout.placement_iterations):
            attempt = {"source": source, "moves": moves, "accepted": False}
            report["candidates"].append(attempt)
            try:
                candidate, changes = _reroute(graph, recognition, current, moves, config, protected)
            except (ValueError, AssertionError, RuntimeError) as error:
                attempt["reason"] = str(error)
                continue
            after, old = candidate.metrics, current.metrics
            attempt.update(changes, length=candidate.net_lengths[source],
                           crossings=after["crossing_count"], empty_area=after["largest_empty_rectangle"]["area"])
            if (changes["affected_nets"] == [source]
                    and candidate.net_lengths[source] < current.net_lengths[source]
                    and after["crossing_count"] <= old["crossing_count"]
                    and after["layout_area"] <= old["layout_area"]
                    and after["largest_empty_rectangle"]["area"] <= old["largest_empty_rectangle"]["area"]):
                current = candidate
                attempt["accepted"] = True
                break
            attempt["reason"] = "shared input access, crossing, or space constraint"
    return current, report


def _placement_trace(graph, recognition, config, final_positions):
    plan = schematic_plan(graph, recognition, config)
    seeds = plan.seeds | plan.ports
    shapes = [footprint(node["kind"], seeds[node["id"]]) for node in graph.nodes]
    bounds = footprint_bounds(shapes)
    x0,y0,x1,y1 = bounds
    cells = set().union(*(shape.body for shape in shapes))
    area = (x1-x0+1)*(y1-y0+1)
    hpwl = 0
    for net in recognition.nets.values():
        pins = [shapes[net.id].output, *(shapes[p.node].inputs[p.index] for p in net.sinks)]
        xs, ys = zip(*pins)
        hpwl += max(xs)-min(xs) + max(ys)-min(ys)
    return {
        "seed_pitch": plan.pitch, "area": area, "bounds": bounds,
        "component_footprint_area": len(cells), "component_occupancy_ratio": len(cells)/area,
        "pin_bbox_wire_lower_bound": hpwl, "routed_wire_length": None,
        "moved_during_schematic_placement": {
            i: {"seed": point, "routed": final_positions[i]} for i, point in seeds.items()
            if point != final_positions[i]
        },
        "seed_coordinates": seeds,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(prog="verilog2tc compact-topology", description=__doc__)
    parser.add_argument("rtl", nargs="+")
    parser.add_argument("-t", "--top", required=True)
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument("-n", "--cycles", type=int, default=200)
    parser.add_argument("-c", "--layout-config")
    parser.add_argument("-s", "--layout-style", choices=("readable", "compact", "hierarchical"))
    parser.add_argument("--objective", choices=("readable", "balanced", "compact"))
    parser.add_argument("--organization", choices=("adaptive", "flat", "hierarchical"))
    parser.add_argument("--signal-organization",
                        choices=("adaptive", "component_driven", "backbone_driven"))
    parser.add_argument("--effort", choices=("fast", "normal", "thorough"))
    parser.add_argument("--layout-seed", type=int)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--residual", action="store_true",
                      help="Export just before/after the residual selector-input refinement")
    mode.add_argument("--local-geometry", action="store_true",
                      help="Export four local placement stages after selector-input refinement")
    opts = parser.parse_args(argv)
    if opts.cycles < 1:
        parser.error("cycles must be positive")
    if opts.output.exists():
        parser.error(f"Choose a new output directory: {opts.output}")
    resolved = ConfigResolver.resolve(
        mode="pcl",
        json_path=opts.layout_config,
        cli_overrides={
            "objective": opts.objective,
            "organization": opts.organization,
            "signal_organization": opts.signal_organization,
            "effort": opts.effort,
            "seed": opts.layout_seed,
            "layout_style": opts.layout_style,
        },
    )
    ConfigResolver.record_mode_usage(resolved, "pcl")
    config = resolved.config
    design, top = run_yosys_to_json(opts.rtl, opts.top)
    graph, clocks = map_yosys_to_tc(design, top)
    debug = {}
    blob, _ = route_and_emit(graph, layout="pcl", reserve_tracks=True, config=config, debug=debug, verbose=False)
    stages, trace = compact_topology(graph, parse_circuit_bytes(blob), debug, config)
    baseline = stages["baseline"]
    recognition = debug["recognition"]
    logical_coordinates = [c["pos"] for c in layout_components(graph, baseline.board["components"])]
    trace["placement"] = _placement_trace(graph, recognition, config, logical_coordinates)
    trace["physical_netlist_sha256"] = hashlib.sha256(
        json.dumps(graph.nodes, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    construct = debug["trace"]["schematic"]
    trace["routing_budget"] = {
        "route_pair_expansions": config.routing.search_budget, "ripup_rounds": config.routing.ripup_iterations,
    }
    if opts.residual or opts.local_geometry:
        before = stages["final"]
        after, trace["residual"] = refine_residual(graph, recognition, before, config)
        if opts.local_geometry:
            from .tc_local_geometry import optimize_local_geometry
            stages, trace["local_geometry"] = optimize_local_geometry(graph, recognition, after, config)
            baseline = after
        else:
            stages = {"before": before, "after": after}
            baseline = before
    trace["baseline_routing"] = {
        name: construct[name] for name in ("channel_repair", "widened_channel", "route_refinement")
    }
    opts.output.mkdir(parents=True)
    (opts.output/"effective_config.json").write_text(
        json.dumps(resolved.debug_dict(layout_mode="pcl"), indent=2)+"\n",
        encoding="utf-8",
    )
    reports = {}
    for name, stage in stages.items():
        if name != "baseline":
            from .tc_workshop import bounds, center_offset
            board = stage.board
            dx, dy = center_offset(board["components"], bounds(board["components"], board["wires"]))
            remapped = _remapped(lambda p: (p[0]+dx, p[1]+dy), board, stage.context, stage.tracks)
            required = {t["net"] for t in stage.tracks if t["kind"] == "Logical Bus" and t["actual"]}
            stage = _checked(graph, recognition, *remapped, required)
        folder = opts.output/name
        folder.mkdir()
        circuit = folder/"circuit.data"
        circuit.write_bytes(blob if name == "baseline" else
                            serialize_circuit_v16(_header(stage.board), stage.board["components"], stage.board["wires"]))
        validate_layout(graph, parse_circuit_bytes(circuit.read_bytes(), legacy_fallback=False))
        equivalence = verify_against_iverilog(opts.rtl, top, graph, str(circuit), clocks, cycles=opts.cycles)
        for view, style in (
            ("preview", {}), ("empty_space", {"empty_space": stage.empty}),
            ("functional_regions", {"overlay": True}),
            ("routing_channels", {"overlay": True, "tracks": stage.tracks, "channels": stage.channels}),
        ):
            svg = draw_readback(stage.board, stage.readback, stage.context, f"{top} / {name}", **style)
            (folder/f"{view}.svg").write_text(svg, encoding="utf-8")
        reports[name] = {**stage.metrics, "DRC": "pass", "LVS": "pass", "equivalence": equivalence}
        print(name, (stage.metrics["layout_width"],stage.metrics["layout_height"]),
              "wire length", stage.metrics["total_wire_length"], "crossings", stage.metrics["crossing_count"])
    trace["stage_coordinates"] = {name: stage.coordinates() for name, stage in stages.items()}
    trace["stage_logical_bus_tracks"] = {
        name: [track for track in stage.tracks if track["kind"] == "Logical Bus"]
        for name, stage in stages.items()
    }
    lengths = {
        "nets": {net: {"names": info["names"], "width": info["width"]}
                 for net,info in baseline.readback.nets.items()},
        "stages": {name: stage.net_lengths for name,stage in stages.items()},
    }
    files = {
        "comparison": reports, "compaction_trace": trace,
        "empty_space_report": {name: stage.empty for name,stage in stages.items()},
        "channel_capacity_report": {name: stage.channels for name,stage in stages.items()},
        "net_length_comparison": lengths,
    }
    for name, result in files.items():
        (opts.output/f"{name}.json").write_text(json.dumps(result, indent=2)+"\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
