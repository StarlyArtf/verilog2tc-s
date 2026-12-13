"""Score architectural continuity on the same recognized graph for each layout."""

from bisect import bisect_left, bisect_right
import math
from statistics import mean, median

from .tc_layout_invariants import check_invariants, mandatory_failures
from .tc_structure import CONTROL, Recognition
from .tc_topology import bus_groups


def _bounds(points):
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def _distance(a,b):
    return abs(a[0]-b[0])+abs(a[1]-b[1])


def _ratio(values):
    return mean(values) if values else None


def _clip_length(a, b, bounds):
    x0,y0,x1,y1 = bounds
    x,y = a
    u,v = b
    if x == u and x0 < x < x1:
        return max(0, min(max(y,v),y1)-max(min(y,v),y0))
    if y == v and y0 < y < y1:
        return max(0, min(max(x,u),x1)-max(min(x,u),x0))
    return 0


def measure(recognition: Recognition, board: dict, geometry) -> dict:
    """Return normalized losses or None when a structure is absent."""
    positions = [component["pos"] for component in board["components"]]
    indexed = sorted((x,y,n) for n,(x,y) in enumerate(positions))
    xkeys = [x for x,_,_ in indexed]
    selected_ids = set()

    def collect_selected(item):
        selected_ids.add(item.id)
        for child in item.children:
            collect_selected(child)

    collect_selected(recognition.root)
    fragmentation, repeated, aux = [], [], []
    for item in recognition.structures:
        nodes = item.nodes
        if item.kind not in ("attach", "repeat", "bit_slice") and len(nodes) > 1:
            members = set(nodes)
            x0,y0,x1,y1 = _bounds([positions[n] for n in nodes])
            nearby = indexed[bisect_left(xkeys,x0):bisect_right(xkeys,x1)]
            intruders = sum(y0 <= y <= y1 and n not in members for _,y,n in nearby)
            fragmentation.append(intruders / (len(nodes)+intruders))
        shapes = item.hints.get("slices") or item.hints.get("instances")
        if shapes and item.kind in ("carry_chain", "repeat") and item.id in selected_ids:
            reference = [(positions[n][0]-positions[shapes[0][0]][0],
                          positions[n][1]-positions[shapes[0][0]][1]) for n in shapes[0]]
            for shape in shapes[1:]:
                base = positions[shape[0]]
                offsets = [(positions[n][0]-base[0],positions[n][1]-base[1]) for n in shape]
                error = sum(_distance(a,b) for a,b in zip(reference,offsets))
                span = sum(_distance(p,(0,0)) for p in reference+offsets)
                repeated.append(error/max(1,span))
        if item.kind == "register_bank" and item.id in selected_ids:
            points = [positions[n] for n in nodes]
            distance = [_distance(a,b) for a,b in zip(points,points[1:])]
            spacing = median(distance)
            repeated.append(sum(abs(d-spacing) for d in distance)/max(1,sum(distance)))
        if item.kind == "attach" and item.id in selected_ids:
            a,b = (positions[n] for n in nodes)
            d = _distance(a,b)
            aux.append(d/(d+8))

    path = [positions[n] for n in recognition.datapath]
    path_steps = [((u-x),(v-y)) for (x,y),(u,v) in zip(path,path[1:])]
    continuity = (sum(abs(dy)+max(0,-dx) for dx,dy in path_steps)
                  / max(1,sum(abs(dx)+abs(dy) for dx,dy in path_steps))) if path_steps else None
    port_pairs = [
        (geometry.footprints[n.id].output,geometry.footprints[p.node].inputs[p.index])
        for n in recognition.nets.values() for p in n.sinks
        if not n.feedback and n.role not in CONTROL
    ]
    align = _ratio([abs(a[1]-b[1])/max(1,_distance(a,b)) for a,b in port_pairs])

    groups = []
    for bits in (bus_groups(recognition.nets) | recognition.logical_buses).values():
        track_positions = [positions[n][1] for _,n in bits]
        deltas = [b-a for a,b in zip(track_positions,track_positions[1:])]
        inversions = min(sum(d<=0 for d in deltas),sum(d>=0 for d in deltas))
        groups.append(inversions/len(deltas))

    invariants = check_invariants(None, recognition, dict(enumerate(positions)))
    mandatory = mandatory_failures(invariants)
    checked_mandatory = [item for item in invariants if item.mandatory]
    deformations = [
        item.value for item in invariants
        if item.mandatory and item.name in ("equal_slice_geometry", "equal_instance_geometry")
        and item.value is not None
    ]
    structure_whitespace = []
    for item in recognition.structures:
        if (item.id not in selected_ids or len(item.nodes) < 2
                or item.kind in ("attach", "repeat", "bit_slice")):
            continue
        points = [positions[node] for node in item.nodes]
        x0, y0, x1, y1 = _bounds(points)
        area = (x1-x0+1)*(y1-y0+1)
        structure_whitespace.append(1-len(points)/max(1, area))

    detours, wire_length = [], []
    for network in geometry.nets:
        endpoints = sorted(network["endpoints"])
        if len(endpoints) < 2:
            continue
        x0, y0, x1, y1 = _bounds(endpoints)
        hpwl = (x1-x0)+(y1-y0)
        length = sum(_distance(a,b) for wire in network["wires"]
                     for a,b in zip(wire["points"],wire["points"][1:]))
        wire_length.append(length)
        detours.append(max(0, length-hpwl))

    driver_nodes = {shape.output:i for i,shape in enumerate(geometry.footprints) if shape.output is not None}
    costs = {"control": [0,0], "feedback": [0,0]}
    if len(path) >= 2:
        box = _bounds(path)
        for network in geometry.nets:
            node = next((driver_nodes[p] for p in sorted(network["endpoints"]) if p in driver_nodes), None)
            info = recognition.nets.get(node)
            if not info or not (info.feedback or info.role in CONTROL):
                continue
            category = costs["feedback" if info.feedback else "control"]
            for wire in network["wires"]:
                for a,b in zip(wire["points"],wire["points"][1:]):
                    category[0] += _clip_length(a,b,box)
                    category[1] += _distance(a,b)
    width,height = geometry.bounds
    body = sum(len(f.body) for f in geometry.footprints)
    layout_area = (width+1)*(height+1)
    # Raw occupied-area ratios are clustered near one for every schematic.
    # Normalize the footprint against the component body area so a 3x global
    # expansion is distinguishable from ordinary pin-channel whitespace.
    expansion = layout_area/max(1,body)
    wasted = max(0.0, min(1.0, math.log(max(1.0, expansion))/math.log(1000.0)))
    routing = geometry.crossings + geometry.bends
    return {
        "chain_folding": _ratio([int(not c.passed) for c in invariants if c.name == "forward_sequence"]),
        "structure_fragmentation": _ratio(fragmentation),
        "repeated_structure_inconsistency": _ratio(repeated),
        "datapath_discontinuity": continuity,
        "pin_misalignment": align,
        "auxiliary_logic_separation": _ratio(aux),
        "bus_disorganization": _ratio(groups),
        "control_datapath_interference": costs["control"][0]/costs["control"][1] if costs["control"][1] else None,
        "feedback_intrusion": costs["feedback"][0]/costs["feedback"][1] if costs["feedback"][1] else None,
        "routing_complexity": routing / max(1,routing+len(port_pairs)),
        "wasted_space": wasted,
        "structure_invariant_violations": len(mandatory)/max(1,len(checked_mandatory)),
        "rigid_region_deformation": _ratio(deformations),
        "main_datapath_straightness": 1-continuity if continuity is not None else None,
        "recursive_whitespace": _ratio(structure_whitespace),
        "routing_skeleton_deviation": sum(detours)/max(1,sum(wire_length)) if wire_length else None,
        "mandatory_invariant_failures": len(mandatory),
    }


def semantic_cost(metrics: dict) -> float:
    weights = {
        "chain_folding": 4,
        "structure_fragmentation": 18,
        "repeated_structure_inconsistency": 16,
        "datapath_discontinuity": 16,
        "pin_misalignment": 12,
        "auxiliary_logic_separation": 10,
        "bus_disorganization": 9,
        "control_datapath_interference": 7,
        "feedback_intrusion": 6,
        "routing_complexity": 5,
        "wasted_space": 18,
        "structure_invariant_violations": 40,
        "rigid_region_deformation": 30,
        # Straightness is the complement of discontinuity, for display only.
        "recursive_whitespace": 8,
        "routing_skeleton_deviation": 6,
    }
    measured = [(value, weights[key]) for key, value in metrics.items()
                if key in weights and value is not None]
    if not measured:
        return 0.0
    return sum(value*weight for value, weight in measured)/sum(weight for _, weight in measured)
