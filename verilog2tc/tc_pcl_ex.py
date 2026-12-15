"""PCL-guided area-first packing with pass-through component bodies."""
from collections import defaultdict
from math import sqrt

from .tc_floorplan import Grammar
from .tc_geometry import footprint
from .tc_layout_invariants import (
    PORT_KINDS, check_port_boundaries, footprint_bounds, port_order,
)
from .tc_place import compute_levels
from .tc_primitives import DECODER_PIN, DECODER_PINS, live_inputs, wire_inputs
from .tc_regions import RIGID, selected_regions
from .tc_search_budget import checkpoint, timed
from .tc_workshop import CANVASES, require_size


def check_boundary(parts, shapes, wires):
    check_port_boundaries(parts, shapes, gaps=(1, 1))
    from .tc_pin_map import pin_plan
    if (interface := pin_plan()) and interface.extended:
        return  # Wires may escape on any face. Pin rays are checked on readback.
    for part, shape in zip(parts, shapes, strict=True):
        if part["kind"] == "cc_input":
            if any(x < shape.output[0] for w in wires for x, _ in w["points"]):
                raise ValueError("Wire outside PCL-ex input edge")
            break
    for part, shape in zip(parts, shapes, strict=True):
        if part["kind"] == "cc_output":
            if any(x > shape.inputs[0][0] for w in wires for x, _ in w["points"]):
                raise ValueError("Wire outside PCL-ex output edge")
            break


def _consumer_levels(graph, levels):
    """Move slack towards sources without following feedback across storage."""
    users = defaultdict(list)
    for node in graph.nodes:
        for source in live_inputs(node):
            users[source].append(node["id"])
    for i in reversed(graph.topo_order()):
        if users[i] and graph.nodes[i]["kind"] not in PORT_KINDS:
            levels[i] = min(levels[j] for j in users[i])-1


def _blocks(graph, recognition, config, gap, consumer_order):
    """Pack mandatory patterns as one rectangle, with a shared physical pitch."""
    levels = compute_levels(graph)
    if consumer_order:
        _consumer_levels(graph, levels)
    pads = defaultdict(list)
    core = set()
    for n in graph.nodes:
        if n["kind"] == DECODER_PIN:
            pads[n["inputs"][0]].append(n["id"])
        elif n["kind"] not in PORT_KINDS:
            core.add(n["id"])
    groups = []
    grammar = Grammar(graph, recognition, config, orientation="wide", compact=True)
    for item in selected_regions(recognition.root):
        if item.kind in RIGID:
            slots = grammar.layout(item).slots
            groups.append({i: p for i, p in slots.items() if i in core})
            core.difference_update(slots)
    groups.extend({i: (0, 0)} for i in sorted(core))
    groups = [group for group in groups if group]
    groups.sort(key=lambda group: (min(levels[i] for i in group), min(group)))
    for group in groups:
        kinds = {i: graph.nodes[i]["kind"] for i in group}
        x0, y0, x1, y1 = footprint_bounds(footprint(k, (0, 0)) for k in set(kinds.values()))
        px, py = x1-x0+1+gap[0], y1-y0+1+gap[1]
        anchors = {i: (x*px, y*py) for i, (x, y) in group.items()}
        left, top, right, bottom = footprint_bounds(footprint(kinds[i], p) for i, p in anchors.items())
        for owner in group:
            for pad in pads.get(owner, ()):
                idx = graph.nodes[pad]["settings"][0]
                dx, dy = DECODER_PINS[kinds[owner]][idx]
                x, y = anchors[owner]
                anchors[pad] = x+dx, y+dy
        yield right-left+1, bottom-top+1, {i: (x-left, y-top) for i, (x, y) in anchors.items()}


def _columns(blocks, height, gap):
    """Stack full footprint boxes. Zero gap permits adjacent bodies."""
    x = y = width = used = 0
    columns = defaultdict(list)
    for w, h, offsets in blocks:
        if y and y+h > height:
            x += width + gap[0]
            y = width = 0
        columns[x].append((y, h, offsets))
        width = max(width, w)
        used = max(used, y+h)
        y += h + gap[1]
    return columns, x+width, used


@timed("placement")
def _pack(graph, recognition, config, gap, consumer_order=False, height_limit=None, *, sweeps=0):
    blocks = list(_blocks(graph, recognition, config, gap, consumer_order))
    inputs, outputs = (port_order(graph.nodes, kind) for kind in ("cc_input", "cc_output"))
    port_height = 8*(max(len(inputs), len(outputs))-1)+5
    from .tc_pin_map import pin_plan
    if interface := pin_plan(graph):
        port_height = max(port_height, max(interface.rows.values())-min(interface.rows.values())+5)
    minimum = max(port_height, max((h for _, h, _ in blocks), default=1))
    side = CANVASES[config.canvas_target][1]
    ideal = sqrt(sum((w+gap[0])*(h+gap[1]) for w, h, _ in blocks))
    heights = ({max(minimum, height_limit)} if height_limit is not None
               else {minimum, side})
    steps = {"fast": 4, "normal": 10, "thorough": 20}[config.effort]
    if height_limit is None:
        for step in range(steps+1):
            heights.add(max(minimum, min(side, round(ideal*(0.5+2*step/steps)))))
    best = None
    for limit in sorted(heights):
        checkpoint()
        columns, width, height = _columns(blocks, limit, gap)
        height = max(port_height, height)
        clearance = gap[0] + gap[1]
        left = -4-clearance
        right = max(width+3+clearance, left+8)
        pos = {}
        for nodes, x in ((inputs, left), (outputs, right)):
            start = (height-1-8*(len(nodes)-1))//2
            pos.update({n: (x, start+8*j) for j, n in enumerate(nodes)})
        width = (right+3 if outputs else width) - (left-2 if inputs else 0)
        key = (max(width, height) > side, width*height, max(width, height))
        if best is None or key < best[0]:
            best = key, pos, width, height, columns
    _, pos, width, height, columns = best
    if interface:
        pos.update({n: (pos[n][0], height//2+y) for n, y in interface.rows.items()})

    def place_stack(x, key):
        stack = columns[x]
        last, h, _ = stack[-1]
        slack = height-last-h
        y = 0
        for j, (_, h, offsets) in enumerate(sorted(stack, key=key)):
            top = y + slack*(2*j+1)//(2*len(stack))
            pos.update({i: (x+dx, top+dy) for i, (dx, dy) in offsets.items()})
            y += h + gap[1]

    def input_row(entry):
        rows = [pos[p][1] for n in entry[2] for p in wire_inputs(graph.nodes[n]) if p in pos]
        return sum(rows)/len(rows) if rows else height/2

    for x in columns:
        place_stack(x, input_row)

    if sweeps:
        # Include the consumers of each block, even across feedback edges.
        # Keep ports fixed and move every rigid block as a unit.
        links = defaultdict(list)
        for node in graph.nodes:
            i = node["id"]
            for src in wire_inputs(node):
                links[i].append(src)
                links[src].append(i)

        def neighbor_row(entry):
            offsets = entry[2]
            rows = [pos[p][1] for i in offsets for p in links[i] if p not in offsets]
            return sum(rows)/len(rows) if rows else pos[next(iter(offsets))][1]

        for step in range(sweeps):
            checkpoint()
            for x in sorted(columns, reverse=step % 2 == 0):
                place_stack(x, neighbor_row)
    require_size((0, 0, width-1, height-1), target=config.canvas_target)
    return pos, width, height


def _sealed(router, live):
    # A terminal surrounded on all sides cannot even start an A* path.
    return {net for (x, y), net in router.pin_net.items() if net in live and not any(
        router._can_use_cell(x+dx, y+dy, 0, net, is_via=True)
        for dx, dy in router.DIRECTIONS)}


@timed("placement")
def _pack_pins(graph, recognition, config, pitch, consumer_order):
    """Stack overlapping blocks by pin coordinates, keeping each rigid group intact."""
    from .tc_geometry import auxiliary_pins, layout_footprint

    blocks = list(_blocks(graph, recognition, config, (0, 0), consumer_order))
    inputs, outputs = (port_order(graph.nodes, kind) for kind in ("cc_input", "cc_output"))
    port_height = 8*(max(len(inputs), len(outputs))-1)+5
    from .tc_pin_map import pin_plan
    if interface := pin_plan(graph):
        port_height = max(port_height, max(interface.rows.values())-min(interface.rows.values())+5)
    limit = max(port_height, max((h for _, h, _ in blocks), default=1),
                round(sqrt(len(blocks)*pitch[0]*pitch[1])))
    x = y = width = height = 0
    pos = {}
    occupied = set()
    for w, h, offsets in blocks:
        checkpoint()
        pins = set()
        for i, anchor in offsets.items():
            shape = layout_footprint(graph.nodes[i]["kind"], anchor)
            pins.update(shape.inputs)
            pins.update(shape.outputs)
            pins.update(auxiliary_pins(graph.nodes[i]["kind"], anchor))
        # A collision advances the trial by one cell, not by a body width.
        while True:
            if y+h > limit:
                x += pitch[0]
                y = 0
            if not any((x+dx, y+dy) in occupied for dx, dy in pins):
                break
            y += 1
        occupied.update((x+dx, y+dy) for dx, dy in pins)
        pos.update({i: (x+dx, y+dy) for i, (dx, dy) in offsets.items()})
        width = max(width, x+w)
        height = max(height, y+h)
        y += pitch[1]

    height = max(height, port_height)
    clearance = pitch[0]-1
    left = -4-clearance
    right = max(width+3+clearance, left+8)
    for nodes, col in ((inputs, left), (outputs, right)):
        start = (height-1-8*(len(nodes)-1))//2
        pos.update({n: (col, start+8*j) for j, n in enumerate(nodes)})
    width = (right+3 if outputs else width) - (left-2 if inputs else 0)
    require_size((0, 0, width-1, height-1), target=config.canvas_target)
    return pos, width, height


def pack_and_route(graph, recognition, config, nets, attempts, verbose):
    from .tc_route import MazeRouter, RoutingFailure

    live = {src for node in graph.nodes for src in wire_inputs(node)}
    # Keep small steps near contact, then open wider tracks for dense cuts.
    gaps = [(0, 0), (1, 0), (1, 1), (2, 1), (2, 2), (3, 2), (4, 3)]
    count = min(len(gaps), config.layout.layout_feedback_iterations+3)
    schedule = [(gap, False) for gap in gaps[:count]]
    # Before paying for wide routing channels, cluster drivers with their
    # earliest consumers. This reduces the number of nets crossing each cut.
    if config.effort != "fast":
        schedule.extend([((3, 2), True), ((4, 3), True)])
    schedule.extend([((5, 5), False), ((7, 4), False)])
    pitches = [(1, 1), (2, 2), (3, 2), (4, 3)]
    if config.effort == "fast":
        pitches = pitches[::2]
    elif config.effort == "thorough":
        pitches.insert(1, (2, 1))
    # A dense pin array can saturate routing cuts. Try consumer-ordered
    # columns before the widest pitches, still routing through bodies.
    retries = [(2, 1), (3, 2), (4, 3)]
    if config.effort == "thorough":
        retries.insert(0, (1, 1))
    # Keep consumer clustering for one more widening step. Switching
    # to source order can congest the same cut even at larger gaps.
    retries.append((5, 4))
    # Try the widest horizontal pitch with both orderings. A balanced
    # reduction tree can need more space between successive columns.
    widest = schedule[-1][0]
    schedule = [(gap, True) for gap in retries] + schedule[-2:] + [(widest, True)]
    trials = [(p, True, True, None, 0) for p in pitches]
    sweeps = min(4, config.optimization.crossing_sweeps) if config.effort != "fast" else 0
    for gap, order in schedule:
        # Retry the last moderate gap with bidirectional ordering before
        # opening wide channels. Keep the original order as a fallback.
        if sweeps and order and gap == (4, 3):
            trials.append((gap, order, False, None, sweeps))
        trials.append((gap, order, False, None, 0))
    if len(graph.nodes) >= 128:
        # Very wide PCL-ex trials can be area-efficient yet impossible to
        # route. Add controlled heights so the router can use the second
        # dimension instead of forcing every long connection down one strip.
        base_height = max(48, round(sqrt(len(graph.nodes) * 32)))
        for factor in (0.5, 0.75, 1.0, 1.4, 1.9):
            trials.append(((3, 2), True, False,
                           max(24, round(base_height * factor)), 0))
    from .tc_pin_map import pin_plan
    interface = pin_plan(graph)
    if interface and len(graph.nodes) > 128:
        # Sparse external rows and large cut demand need wider internal lanes.
        spread = min(22, max(6, int(sqrt(len(graph.nodes))*0.9)))
        trials.insert(0, ((spread, spread), True, False, None, 0))

    def pcl_fallback():
        from .tc_geometry import footprint, auxiliary_pins
        from .tc_layout_invariants import port_order
        from .tc_route import MazeRouter
        try:
            from .tc_pcl import plan_products, route_products
            plan = plan_products(graph, nets, recognition)
            positions, wires, rotations, pcl_trace = route_products(
                graph, nets, config, plan, 0, transport_policy="cost",
                ignore_bodies=True,
            )
            if any(rotations.values()):
                raise ValueError("PCL-ex fallback cannot carry rotated PCL geometry")
            core = set()
            for node in graph.nodes:
                if node["kind"] in PORT_KINDS:
                    continue
                shape = footprint(node["kind"], positions[node["id"]], 0)
                core.update(shape.body)
                core.update(shape.inputs)
                core.update(shape.outputs)
                core.update(auxiliary_pins(node["kind"], positions[node["id"]], 0))
            core_x0, core_x1 = min(x for x, _ in core), max(x for x, _ in core)
            core_y0, core_y1 = min(y for _, y in core), max(y for _, y in core)
            inputs = port_order(graph.nodes, "cc_input")
            outputs = port_order(graph.nodes, "cc_output")
            left = core_x0 - 8
            right = core_x1 + 8
            if interface:
                # A custom pin map already defines rows, directions and fixed
                # slots. Preserve that interface while reusing PCL's internal
                # component geometry.
                interface.place(positions, margin=8)
            else:
                if inputs:
                    start = (core_y0 + core_y1 - 8*(len(inputs)-1)) // 2
                    positions.update({node: (left, start + 8*j)
                                      for j, node in enumerate(inputs)})
                if outputs:
                    start = (core_y0 + core_y1 - 8*(len(outputs)-1)) // 2
                    positions.update({node: (right, start + 8*j)
                                      for j, node in enumerate(outputs)})
            router = MazeRouter(
                graph, positions, pad=2, config=config, nets=nets,
                ignore_bodies=True,
            )
            if not (interface and interface.extended):
                for node in graph.nodes:
                    shape = router.footprints[node["id"]]
                    if node["kind"] == "cc_input":
                        router.xmin = shape.output[0]
                    elif node["kind"] == "cc_output":
                        router.xmax = shape.inputs[0][0]
            ok, failed = router.route_all(
                config.routing.ripup_iterations, fanout_first=True,
            )
            if not ok:
                raise RuntimeError(f"PCL geometry could not reroute {failed} nets")
            attempts.append({
                "fallback": "pcl",
                "routed": True,
                "ignore_component_bodies": True,
                "trace": pcl_trace,
            })
            return positions, router.export_wires()
        except (AssertionError, RuntimeError, ValueError) as error:
            attempts.append({"fallback": "pcl", "routed": False, "error": str(error)})
            return None

    if len(graph.nodes) >= 256:
        fallback = pcl_fallback()
        if fallback is not None:
            return fallback
    for gap, consumer_order, pins_only, height_limit, sweeps in trials:
        if pins_only:
            pos, width, height = _pack_pins(
                graph, recognition, config, gap, consumer_order,
            )
        else:
            pos, width, height = _pack(
                graph, recognition, config, gap, consumer_order,
                height_limit=height_limit, sweeps=sweeps,
            )
        if interface:
            interface.place(pos, margin=max(6, gap[0]+4))
        router = MazeRouter(graph, pos, pad=5 if interface and interface.extended else 0, config=config, nets=nets, ignore_bodies=True)
        if not (interface and interface.extended):
            for node in graph.nodes:
                shape = router.footprints[node["id"]]
                if node["kind"] == "cc_input":
                    router.xmin = shape.output[0]
                elif node["kind"] == "cc_output":
                    router.xmax = shape.inputs[0][0]
        margin = min((CANVASES[config.canvas_target][1]-height)//2, 10)
        dense = (gap in gaps and not consumer_order) or (pins_only and gap[0] <= 3)
        pad = min(margin, 2 if dense or sweeps else 10)
        router.ymin -= pad
        router.ymax += pad
        failed = _sealed(router, live)
        trial = dict(gap=gap, width=width, height=height, sealed=len(failed),
                     order="consumer" if consumer_order else "source")
        if sweeps:
            trial["crossing_sweeps"] = sweeps
        if pins_only:
            trial["pin_pitch"] = trial.pop("gap")
        elif height_limit is not None:
            trial["height_limit"] = height_limit
        attempts.append(trial)
        if not failed or all(len(nets[n].sinks) == 1 for n in failed):
            # Exhaust wire-only recovery before opening any component gaps.
            rounds = config.routing.ripup_iterations
            if interface and gap[0] >= 10:
                # The sparse trial uses the normal per-connection search limit.
                router.expansion_limit = None
            elif dense:
                router.expansion_limit = config.routing.search_budget * max(1, len(live)//48)
                rounds = min(rounds, 2)
            elif consumer_order and pins_only:
                router.expansion_limit = config.routing.search_budget * max(4, len(live)//16)
            else:
                router.expansion_limit = config.routing.search_budget * max(4, len(live)//6)
            ok, _ = router.route_all(rounds, fanout_first=True)
            if not ok and margin > pad:
                router.ymin -= margin-pad
                router.ymax += margin-pad
                router.expansion_limit = router.search_expansions + config.routing.search_budget
                ok, _ = router.route_all(0,
                                         active_nets=set(router.failed_nets), fanout_first=True)
            trial["expansions"] = router.search_expansions
            failed = router.failed_nets
            if ok:
                trial["routed"] = True
                return pos, router.export_wires()
        trial.update(routed=False, failed=len(failed))
        if verbose:
            print(f"  [pcl-ex] {width}x{height} "
                  f"{'pitch' if pins_only else 'gap'}={gap} failed={len(failed)}")
    fallback = pcl_fallback()
    if fallback is not None:
        return fallback
    raise RoutingFailure(f"PCL-ex routing failed after {attempts}")


def body_contacts(board):
    """Report physical intersections intentionally ignored by PCL-ex DRC."""
    from collections import Counter
    from .tc_layout_quality import _wire_cells

    shapes = [footprint(c["kind"], c["pos"], c["rot"]) for c in board["components"]]
    bodies = Counter(p for shape in shapes for p in shape.body)
    wire_sites = set()
    for wire in board["wires"]:
        wire_sites.update(_wire_cells(wire["points"]))
    return {
        "overlapping_body_cells": sum(count > 1 for count in bodies.values()),
        "pins_in_body": sum(p in bodies for shape in shapes for p in (*shape.inputs, *shape.outputs)),
        "wire_cells_in_body": len(wire_sites.intersection(bodies)),
    }
