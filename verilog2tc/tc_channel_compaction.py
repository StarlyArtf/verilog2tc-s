"""Close empty routing seams by translating intact parts of a decoded v16 board."""

import argparse
import json
from pathlib import Path

from .equivalence import verify_against_iverilog
from .structured_routing import draw_readback, load_context
from .tc_binary import build_custom_component_header, parse_circuit_v16, serialize_circuit_v16
from .tc_geometry import check_geometry, layout_footprint
from .tc_layout_invariants import pin_escape, validate_schematic
from .tc_routing_readback import inspect_routes
from .tc_structure import recognize
from .tc_validation import extract_netlist, layout_components, validate_layout


def _rigid_groups(recognition):
    result = []
    todo = [recognition.root]
    while todo:
        item = todo.pop()
        if item.kind in {"carry_chain", "repeat", "register_bank"}:
            result.append(item.nodes)
        todo.extend(item.children)
    return result


def _geometry(graph, board, recognition, context):
    geometry = validate_layout(graph, board)
    components = layout_components(graph, board["components"])
    shapes = [layout_footprint(c["kind"], c["pos"], c["rot"]) for c in components]
    validate_schematic(graph, recognition, components, shapes,
                       (context["input_gap"], context["output_gap"]))
    return geometry, components, shapes


def _occupied(axis, board, components, shapes, tracks, rigid):
    occupied = set()
    for component, shape in zip(components, shapes, strict=True):
        reserved = (*shape.body, *shape.inputs, *shape.outputs,
                    *pin_escape(component["kind"], shape, component["rot"]))
        if reserved:
            cols = [p[axis] for p in reserved]
            occupied.update(range(min(cols), max(cols)+1))
    for wire in board["wires"]:
        occupied.update(p[axis] for p in wire["points"])
    for track in tracks:
        for coordinate in (*track["planned"], *(p for span in track["actual"] for p in span)):
            occupied.add(coordinate[axis])
    for group in rigid:
        anchors = [components[n]["pos"][axis] for n in group]
        occupied.update(range(min(anchors), max(anchors)+1))
    return sorted(occupied)


def _translated(axis, first, amount, board, context, tracks):
    def move(point):
        result = list(point)
        if result[axis] >= first + amount:
            result[axis] -= amount
        return tuple(result)

    return _remapped(move, board, context, tracks)


def _remapped(move, board, context, tracks):
    def bounds(box):
        return (*move(box[:2]), *move(box[2:]))

    components = [{**c, "pos": move(c["pos"])} for c in board["components"]]
    wires = []
    for w in board["wires"]:
        points = [move(p) for p in w["points"]]
        wires.append({**w, "points": points, "start": points[0], "end": points[-1]})
    translated_context = {**context, "regions": {name: bounds(box)
                                                  for name, box in context["regions"].items()}}
    if "internal_bounds" in context:
        translated_context["internal_bounds"] = bounds(context["internal_bounds"])
    translated_tracks = []
    for t in tracks:
        planned = [move(p) for p in t["planned"]]
        normal = 0 if t["preferred_direction"] == "vertical" else 1
        translated_tracks.append({
            **t, "planned": planned, "lane": planned[0][normal],
            "actual": [[move(p) for p in span] for span in t["actual"]],
            "source": move(t["source"]),
            "sinks": [{**s, "point": move(s["point"])} for s in t["sinks"]],
            "branch_access_points": [move(p) for p in t["branch_access_points"]],
        })
    return {**board, "components": components, "wires": wires}, translated_context, translated_tracks


def compact_channels(graph, recognition, board, context, tracks, *, keep=(6, 4), clearance_for=None):
    """Remove only empty rows/columns, and prove each translated board before keeping it."""
    if len(keep) != 2 or any(value < 2 for value in keep):
        raise ValueError("Each axis needs at least two cells of retained channel slack")
    rigid = _rigid_groups(recognition)
    original, components, shapes = _geometry(graph, board, recognition, context)
    cuts = []
    for axis, clearance in enumerate(keep):
        rejected = set()
        while True:
            occupied = _occupied(axis, board, components, shapes, tracks, rigid)
            candidates = []
            for a, b in zip(occupied, occupied[1:]):
                left, right = a+1, b-1
                if left > right or (left, right) in rejected:
                    continue
                slack = clearance if clearance_for is None else clearance_for(axis, left, right, board)
                removable = right-left+1-slack
                if removable > 0:
                    candidates.append((removable, left, right))
            candidates.sort(key=lambda gap: (-gap[0], gap[1]))
            if not candidates:
                break
            amount, left, right = candidates[0]
            for removed in range(amount, 0, -1):
                first = left + (right-left+1-removed)//2
                candidate, moved_context, moved_tracks = _translated(
                    axis,first,removed,board,context,tracks)
                try:
                    geometry, next_components, next_shapes = _geometry(
                        graph,candidate,recognition,moved_context)
                except (AssertionError, ValueError):
                    continue
                if geometry.crossings != original.crossings:
                    continue
                cuts.append({"axis": "x" if axis == 0 else "y", "first": first, "removed": removed})
                board, context, tracks = candidate, moved_context, moved_tracks
                components, shapes = next_components, next_shapes
                break
            else:
                rejected.add((left,right))
    return board, cuts, context, tracks


def run(source, output, metadata, rtl, top, keep, *, cycles=200, clock_ports=()):
    board = parse_circuit_v16(str(source))
    report_path = source.parent/"routing_report.json"
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    module = top or report.get("top_module") or source.parent.name
    graph = extract_netlist(board,check_geometry(board["components"],board["wires"]),module)
    context = load_context(metadata,graph)
    tracks = report.get("tracks", [])
    result,cuts,after_context,after_tracks = compact_channels(
        graph,recognize(graph),board,context,tracks,keep=keep)
    from .tc_workshop import bounds, center_offset, check_canvas
    dx, dy = center_offset(result["components"], bounds(result["components"], result["wires"]))
    result, after_context, after_tracks = _remapped(
        lambda p: (p[0]+dx, p[1]+dy), result, after_context, after_tracks)
    check_canvas(result["components"], result["wires"])
    output.mkdir(parents=True,exist_ok=True)
    header = build_custom_component_header(board["custom_id"],board["description"],board["dependencies"])
    final = output/"circuit.data"
    final.write_bytes(serialize_circuit_v16(header,result["components"],result["wires"]))
    result = parse_circuit_v16(str(final))
    _geometry(graph,result,recognize(graph),after_context)
    before,after = inspect_routes(graph,board,context),inspect_routes(graph,result,after_context)
    assert after.metrics["wire_crossing_count"] == before.metrics["wire_crossing_count"]
    for key,current,inspection,meta,overlay_tracks in (
        ("before",board,before,context,tracks),("after",result,after,after_context,after_tracks)):
        for name,overlay in (("preview",False),("channels",True)):
            svg = draw_readback(current,inspection,meta,f"{graph.name} / {key}",
                                overlay=overlay,tracks=overlay_tracks)
            (output/f"{key}_{name}.svg").write_text(svg,encoding="utf-8")
    metrics = {
        "before": {**before.metrics,"dimensions":before.geometry.bounds},
        "after": {**after.metrics,"dimensions":after.geometry.bounds},
        "cuts": cuts,"retained_channel_slack":keep,"DRC":"pass","LVS":"pass",
        "equivalence": verify_against_iverilog([str(p) for p in rtl], graph.name, graph, str(final),
                                               set(clock_ports), cycles=cycles)
                       if rtl else None,
    }
    (output/"comparison.json").write_text(json.dumps(metrics,indent=2)+"\n",encoding="utf-8")
    print(before.geometry.bounds, "->", after.geometry.bounds, "crossings", after.geometry.crossings,
          "cuts", len(cuts), "equivalence", metrics["equivalence"])


def main(argv=None, *, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    parser.add_argument("source",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("-m","--metadata",type=Path,help="Override the input board's layout_debug directory")
    parser.add_argument("-r", "--rtl",type=Path,nargs="+",default=[])
    parser.add_argument("-t", "--top")
    parser.add_argument("-x", "--keep-x",type=int,default=6)
    parser.add_argument("-y", "--keep-y",type=int,default=4)
    args = parser.parse_args(argv)
    metadata = args.metadata or args.source.parent/"layout_debug"
    run(args.source,args.output,metadata,args.rtl,args.top,(args.keep_x,args.keep_y))


if __name__ == "__main__":
    main()

