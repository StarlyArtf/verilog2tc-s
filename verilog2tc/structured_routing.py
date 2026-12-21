"""Reroute a v16 board without placing or remapping any component."""

import argparse
from dataclasses import asdict
from html import escape
import json
from pathlib import Path
import shutil
import time

from .equivalence import verify_against_iverilog
from .tc_binary import build_custom_component_header, parse_circuit_v16, serialize_circuit_v16
from .tc_geometry import check_geometry, layout_footprint
from .tc_layout_config import LayoutConfig
from .tc_layout_invariants import validate_schematic
from .tc_routing_readback import inspect_routes, line_points
from .tc_structured_routing import StructuredRouter
from .tc_structure import recognize
from .tc_validation import extract_netlist, layout_components


def _write_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _peak_memory():
    """Peak process working set, including the interpreter and diagnostics."""
    import sys

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
                (name, ctypes.c_size_t) for name in ("peak", "working", "peak_paged",
                    "paged", "peak_nonpaged", "nonpaged", "page", "peak_page")]
        kernel = ctypes.WinDLL("kernel32")
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        reader = ctypes.WinDLL("psapi").GetProcessMemoryInfo
        reader.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        counters = Counters()
        size = ctypes.sizeof(counters)
        return counters.peak if reader(kernel.GetCurrentProcess(), ctypes.byref(counters), size) else None
    import resource
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return value if sys.platform == "darwin" else value*1024


def load_context(directory, graph):
    from .tc_provenance import ChunkLowering, ChunkStep, MuxLowering, MuxStep
    from .tc_wide import PortBundle
    path = directory / "schematic_trace.json"
    if not path.exists():
        path = directory / "constructive_trace.json"  # Older debug directories.
    if not path.is_file():
        raise ValueError("Missing track metadata. Compile with -l channels --reserve-tracks --debug")
    trace = json.loads(path.read_text(encoding="utf-8"))
    structure = json.loads((directory / "structure_graph.json").read_text(encoding="utf-8"))
    for node, record in zip(graph.nodes, structure["nodes"], strict=True):
        for key in ("kind","bits","out_bits","inputs","label"):
            if node[key] != record[key]:
                raise ValueError(f"Layout metadata differs from readback for node {node['id']} ({key})")
        if record["instance_path"]:
            graph.instance_paths[node["id"]] = tuple(record["instance_path"])
        if record["provenance"]:
            graph.provenance[node["id"]] = record["provenance"]
    for net in structure["nets"]:
        graph.signal_bits[net["id"]] = tuple(tuple(bit) for bit in net.get("bits",()))
        graph.net_hints[net["id"]] = {"tc_role": net["role"]}
    graph.port_bundles = {
        name: PortBundle(record["name"], record["direction"], record["width"],
                         tuple(tuple(chunk) for chunk in record["chunks"]))
        for name, record in structure.get("port_bundles", {}).items()
    }
    lowering_path = directory / "lowering_provenance.json"
    if lowering_path.is_file():
        data = json.loads(lowering_path.read_text(encoding="utf-8"))
        for record in data["mux_trees"]:
            steps = tuple(MuxStep(**{**step, "inputs": tuple(step["inputs"]),
                                     "selection_range": tuple(step["selection_range"])})
                          for step in record["steps"])
            group = MuxLowering(**{**record, "steps": steps})
            key = (group.cell, group.output_offset) if group.output_offset else group.cell
            graph.mux_lowerings[key] = group
        for index, record in enumerate(data["chunk_groups"]):
            chunks = tuple(ChunkStep(**{**chunk, "components": tuple(chunk["components"])})
                           for chunk in record["chunks"])
            group = ChunkLowering(**{**record, "chunks": chunks})
            graph.chunk_lowerings[group.cell, record.get("stage", index)] = group
    trace["logical_buses"] = structure.get("logical_buses", {})
    trace["region_of"] = {int(key):value for key,value in trace["region_of"].items()}
    trace["legacy_roles"] = {record["net"]: record["kind"] for record in trace["tracks"]}
    trace["datapath"] = tuple(structure["datapath"])
    return trace


def draw_readback(board, readback, context, title, *, overlay=False, heat=False, highlight=None, tracks=(), empty_space=None, channels=()):
    geometry = readback.geometry
    pts = [p for s in geometry.footprints for p in (*s.body,*s.inputs,*s.outputs)]
    pts.extend(p for w in board["wires"] for p in w["points"])
    xs,ys = zip(*pts)
    left,top = min(xs)-14,min(ys)-14
    width,height = max(xs)-left+24,max(ys)-top+16
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{left} {top} {width} {height}">',
           f'<title>{escape(title)}</title>',
           f'<rect x="{left}" y="{top}" width="{width}" height="{height}" fill="#111a25"/>']
    if empty_space or channels:
        x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
        def band(bounds, color, label):
            a,b,c,d = bounds
            out.append(f'<rect x="{a}" y="{b}" width="{c-a+1}" height="{d-b+1}"'
                       f' fill="{color}" fill-opacity=".13"><title>{escape(label)}</title></rect>')
        if empty_space:
            for lo, hi in empty_space["x_strips"]:
                band((lo,y0,hi,y1), "#38b2ac", "Empty column strip")
            for lo, hi in empty_space["y_strips"]:
                band((x0,lo,x1,hi), "#38b2ac", "Empty row strip")
            if greatest := empty_space["largest"]["bounds"]:
                band(greatest, "#72d89e", "Largest empty rectangle")
        for channel in channels:
            lo, hi = channel["start"], channel["end"]
            bounds = (lo,y0,hi,y1) if channel["axis"] == "x" else (x0,lo,x1,hi)
            band(bounds, "#f8bf69", f"Channel: {channel['width']} cells, {channel['parallel_lanes']} lanes used")
    if overlay:
        for name,(x0,y0,x1,y1) in context["regions"].items():
            shade = "#58b6a4" if "Boundary" in name else "#7ea1c5"
            out.append(f'<rect x="{x0}" y="{y0}" width="{max(1,x1-x0)}" height="{max(1,y1-y0)}" fill="{shade}" fill-opacity=".06" stroke="{shade}" stroke-width=".35"><title>{escape(name)}</title></rect>')
        for track in tracks:
            a,b = track["planned"]
            out.append(f'<line x1="{a[0]}" y1="{a[1]}" x2="{b[0]}" y2="{b[1]}" stroke="#f8bf69" stroke-width="1" stroke-dasharray="2 2"><title>reserved {escape(track["channel"])} / net {track["net"]} / lane {track["lane"]}</title></line>')
            if channels and track.get("kind") == "Logical Bus":
                for a, b in track["actual"]:
                    out.append(f'<line x1="{a[0]}" y1="{a[1]}" x2="{b[0]}" y2="{b[1]}"'
                               f' stroke="#ffd078" stroke-width="1.15"><title>retained logical bus net '
                               f'{track["net"]}</title></line>')
    for net,wires in sorted(readback.wires.items()):
        info = readback.nets[net]
        color = "#8aadd1" if info["width"] > 1 else "#b5a0d8"
        if highlight is not None:
            color = "#faad50" if net in highlight else "#354456"
        elif overlay and "control" in info["roles"]:
            color = "#bd91d9"
        elif overlay and "shared_operand" in info["roles"]:
            color = "#63d2b0"
        label = ", ".join(info["names"]) or str(net)
        out.append(f'<g fill="none" stroke="{color}" stroke-width=".56"><title>net {net} · {escape(label)} · {info["width"]} bit</title>')
        for w in wires:
            points = " ".join(f"{x},{y}" for x,y in w["points"])
            out.append(f'<polyline points="{points}"/>')
        for x,y in info["junctions"]:
            out.append(f'<circle cx="{x}" cy="{y}" r=".55" fill="{color}"/>')
        out.append("</g>")
    if heat:
        highest = max(readback.hotspots.values(),default=1)
        for (x,y),count in sorted(readback.hotspots.items()):
            opacity = .06+.55*count/highest
            out.append(f'<rect x="{x}" y="{y}" width="25" height="25" fill="#f6544e" fill-opacity="{opacity:.3f}"><title>{count} crossings</title></rect>')
        for (x,y),(a,b) in readback.crossings.items():
            out.append(f'<circle cx="{x}" cy="{y}" r=".5" fill="#ff8071"><title>net {a} × {b}</title></circle>')
    for c,s in zip(board["components"],geometry.footprints,strict=True):
        y = c["pos"][1]
        color = {"cc_input":"#8cd7aa","cc_output":"#ffbd82"}.get(c["kind"],"#9fb9d0")
        if s.body:
            cx,cy = zip(*s.body)
            out.append(f'<rect x="{min(cx)-.2}" y="{min(cy)-.2}" width="{max(cx)-min(cx)+.4}" height="{max(cy)-min(cy)+.4}" fill="{color}"><title>{escape(c["user_label"] or c["kind"])} rot={c["rot"]}</title></rect>')
        for x,p in (*s.inputs,*s.outputs):
            out.append(f'<circle cx="{x}" cy="{p}" r=".45" fill="{color}"/>')
        if c["kind"] in {"cc_input","cc_output"}:
            out.append(f'<text x="{c["pos"][0]-2}" y="{y-3}" fill="#fff" font-size="3" font-family="monospace">{escape(c["user_label"])}</text>')
    return "\n".join([*out,"</svg>",""])


def _wire_edges(read, only_net=None):
    edges = set()
    for net,wires in read.wires.items():
        if only_net is not None and net != only_net:
            continue
        for wire in wires:
            for p,q in zip(wire["points"],wire["points"][1:]):
                points = line_points(p,q)
                edges.update((net,*sorted((a,b))) for a,b in zip(points,points[1:]))
    return edges


def _track_report(router, read):
    report = []
    for net, track in sorted(router.tracks.items()):
        lines = sorted((a,b) for _,a,b in _wire_edges(read,net)
                       if track.contains(a) and track.contains(b))
        spans = []
        for a,b in sorted(lines):
            if spans and spans[-1][-1] == a:
                spans[-1][-1] = b
            else:
                spans.append([a,b])
        net_info = read.nets[net]
        report.append({"net": net, "role": net_info["roles"][0], "channel": track.kind,
                       "lane": track.coordinate, "preferred_direction": "vertical" if track.vertical else "horizontal",
                       "planned": [track.point(track.start),track.point(track.end)],
                       "actual": spans, "source": net_info["driver"], "sinks": net_info["sinks"],
                       "branch_access_points": [p for p in net_info["junctions"] if track.contains(p)],
                       "pending": []})
    return report


def _abstract_routes(router, read, context, tracks):
    by_net = {track["net"]:track for track in tracks}
    requests = {request.net:channel for channel,request in router.requests}
    membership = context["region_of"]
    paths = []
    for net,info in sorted(read.nets.items()):
        if "inter_region" not in info["roles"]:
            continue
        src_region = membership.get(net)
        track = by_net.get(net)
        paths.append({
            "net": net, "roles": info["roles"], "driver_pin": info["driver"],
            "source_region": src_region, "source_region_bounds": context["regions"].get(src_region),
            "driver_escape": [point for point,axes in sorted(router.escapes.items())
                              if any(net in owners for owners in axes.values()) and
                              abs(point[0]-info["driver"][0])+abs(point[1]-info["driver"][1]) == 1],
            "candidate_channel": requests.get(net),
            "assigned_channel": track["channel"] if track else None,
            "physical_lane": track["lane"] if track else None,
            "detailed_route": ("committed_track" if track else
                               "local_tree_or_retained_readback"),
            "destinations": [{**sink, "region": membership.get(sink["node"])}
                             for sink in info["sinks"]],
        })
    return paths


def _write_readback(folder, board, read, context, tracks, title):
    _write_json(folder / "net_routing_metrics.json", read.nets)
    _write_json(folder / "crossing_pairs.json", [
        {"nets": pair,"crossings": count} for pair,count in sorted(read.pairs.items(),key=lambda p:(-p[1],p[0]))])
    _write_json(folder / "routing_hotspots.json", [
        {"bounds": (x,y,x+24,y+24),"crossings":count} for (x,y),count in
        sorted(read.hotspots.items(),key=lambda p:(-p[1],p[0]))])
    for filename, overlay, heat in (("preview.svg",False,False),("routing_region_map.svg",True,False),
                                    ("crossing_heatmap.svg",True,True)):
        (folder/filename).write_text(draw_readback(board,read,context,title,overlay=overlay,heat=heat,
                                                  tracks=tracks),encoding="utf-8")


def run(base, output, *, rtl=(), top=None, cycles=200, config=None, ablation=True, clock=None):
    config = config or LayoutConfig()
    output.mkdir(parents=True, exist_ok=True)
    original = parse_circuit_v16(str(base))
    geometry = check_geometry(original["components"],original["wires"])
    graph = extract_netlist(original, geometry, top or base.parent.name)
    metadata_dir = base.parent/"layout_debug"
    context = load_context(metadata_dir, graph)
    recognition = recognize(graph)
    router = StructuredRouter(graph, original, context, config)
    header = build_custom_component_header(original["custom_id"],original["description"],original["dependencies"])
    stages = [
        ("A_baseline",lambda: None),
        ("B_shared_tree",router.shared_tree),
        ("C_bus_first",router.bus_first),
        ("D_ordered_tracks",router.ordered_channels),
        ("E_crossing_hotspots",lambda:router.hotspots(min(config.routing.ripup_iterations,config.layout.placement_iterations))),
        ("F_readable",router.readable),
    ]
    comparisons = {}
    original_edges = _wire_edges(router.original)
    prior_metrics = base.parent/"layout_debug"/"layout_metrics.json"
    original_runtime = (json.loads(prior_metrics.read_text(encoding="utf-8")).get("routing_seconds")
                        if prior_metrics.is_file() else None)
    cumulative = 0.0
    debug = output/"layout_debug"
    debug.mkdir(exist_ok=True)
    if debug.resolve() != metadata_dir.resolve():
        # The netlist and component placement are fixed, so this metadata
        # also describes the rerouted board and can be consumed by compact.
        for filename in ("schematic_trace.json", "constructive_trace.json", "structure_graph.json"):
            if (metadata_dir/filename).is_file():
                shutil.copyfile(metadata_dir/filename, debug/filename)
    for name,step in stages:
        folder = output/name if ablation else output
        if ablation:
            folder.mkdir(exist_ok=True)
        started = time.perf_counter()
        previous_events = len(router.events)
        step()
        elapsed = time.perf_counter()-started
        cumulative += elapsed
        if not ablation and name != stages[-1][0]:
            continue
        circuit_file = folder/"circuit.data"
        from .tc_workshop import check_canvas
        wires = original["wires"] if name == stages[0][0] else router.wires()
        check_canvas(original["components"], wires)
        if name == stages[0][0]:
            shutil.copyfile(base,circuit_file)
        else:
            from .tc_wire_comments import annotate_flat
            annotate_flat(graph, original["components"], wires, original_wires=original["wires"],
                          generate=config.wire_comments)
            circuit_file.write_bytes(serialize_circuit_v16(header,original["components"],wires))
        board = parse_circuit_v16(str(circuit_file))
        if original["components"] != board["components"]:
            raise AssertionError("Fixed component records changed")
        read = inspect_routes(graph,board,context)
        logical = layout_components(graph,board["components"])
        shapes = [layout_footprint(c["kind"],c["pos"],c["rot"]) for c in logical]
        validate_schematic(graph,recognition,logical,shapes,(context["input_gap"],context["output_gap"]))
        tracks = _track_report(router,read)
        used = sum(sum(abs(a[0]-b[0])+abs(a[1]-b[1]) for a,b in t["actual"]) for t in tracks)
        reserved = sum(t.end-t.start for t in router.tracks.values())
        stats = {**read.metrics,"component_position_changes":0,"component_rotation_changes":0,
                 "routing_runtime_seconds":elapsed,"cumulative_reroute_seconds":cumulative,
                 "original_export_routing_seconds":original_runtime,"peak_memory_bytes":_peak_memory(),
                 "port_boundary_violations":0,"mandatory_invariant_failures":0,
                 "DRC":"pass","LVS":"pass",
                 "baseline_wire_retention_ratio": len(original_edges & _wire_edges(read))/max(1,len(original_edges)),
                 "trial_route_retention_ratio": None,
                 "routing_channel_utilization":used/max(1,reserved),
                 "routing_channel_overflow":len(router.failed_assignments),
                 "trunk_fragmentation":sum(max(0,len(t["actual"])-1) for t in tracks),
                 "ripup_reroute_count":len(router.events),"stage_accepted_transactions":len(router.events)-previous_events,
                 "equivalence":(verify_against_iverilog(list(map(str,rtl)), graph.name, graph, str(circuit_file),
                                  {clock} if clock else set(),cycles=cycles) if rtl else None)}
        comparisons[name] = stats
        _write_readback(folder,board,read,context,tracks,f"{graph.name} / {name}")
        print(name, read.metrics["wire_crossing_count"], "crossings", elapsed, "s", flush=True)
    if ablation:
        last = output/stages[-1][0]
        shutil.copyfile(last/"circuit.data",output/"circuit.data")
        for key,phase in (("before",stages[0][0]),("after",stages[-1][0])):
            for preview in ("preview.svg","crossing_heatmap.svg"):
                shutil.copyfile(output/phase/preview,debug/f"{key}_{preview}")
    for name in ("net_routing_metrics.json","crossing_pairs.json","routing_region_map.svg","routing_hotspots.json"):
        shutil.copyfile(folder/name,debug/name)
    for file,role in (("operand_bus_a.svg","a"),("operand_bus_b.svg","b"),
                      ("control_trunks.svg","control"),("result_collection.svg","result_collection")):
        owned = {n for n,info in read.nets.items() if role in info["roles"] or role in info["names"]}
        (debug/file).write_text(draw_readback(board,read,context,role,highlight=owned),encoding="utf-8")
    for filename,heat in (("global_routing_plan.svg",True),("track_assignment.svg",False)):
        (debug/filename).write_text(draw_readback(board,read,context,filename,overlay=True,heat=heat,tracks=tracks),encoding="utf-8")
    _write_json(output/"comparison.json",comparisons)
    _write_json(output/"routing_report.json",{
        "top_module":graph.name,
        "fixed_board":str(base),"channels":[asdict(c) for c in router.channels],
        "requests":[{"channel":channel,**asdict(req)} for channel,req in router.requests],
        "tracks":tracks,"abstract_routes":_abstract_routes(router,read,context,tracks),
        "overflow":sorted(router.failed_assignments),"transaction_attempts":dict(router.attempts),
        "accepted_transactions":router.events, "local_astar_attempts":router.local_searches,"protected_operand_pairs":sorted(router.protected_pairs),
        "fallback":"a failed transaction restores its decoded routes and reservations",
        "metric_definitions":{
            "crossings":"unique orthogonal interior lattice positions with two different LVS nets; DRC rejects corner, pin and collinear contacts",
            "repeated_net_pair_crossings":"sum(max(0, crossings per unordered pair - 1))",
            "inter_region_crossings":"both nets tagged Inter-region Channel in the frozen baseline; semantic_inter_region_crossings uses current net roles",
            "bus_trunk_reuse_ratio":"unique shared unit edges traversed on paths to multiple sinks divided by all edges of multi-sink nets",
            "routing_channel_utilization":"occupied length on committed reservations divided by reserved length",
            "trial_route_retention_ratio":"not recoverable from current baseline metadata; baseline_wire_retention_ratio compares physical readbacks",
            "peak_memory_bytes":"process high-water resident memory including analysis and earlier stages",
        },
    })
    return comparisons


def main(argv=None, *, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    parser.add_argument("baseline",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("-r", "--rtl",nargs="+",type=Path,default=[])
    parser.add_argument("-t", "--top")
    parser.add_argument("--clock")
    parser.add_argument("-n", "--cycles",type=int,default=200)
    parser.add_argument("-f", "--final-only",action="store_true")
    args = parser.parse_args(argv)
    run(args.baseline,args.output,rtl=args.rtl,top=args.top,cycles=args.cycles,ablation=not args.final_only,clock=args.clock)


if __name__ == "__main__":
    main()

