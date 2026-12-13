"""Generic routed corridor specimens used by Stage 4.5 acceptance."""

from dataclasses import asdict, replace

from verilog2tc.tc_channel_feedback import MacroChannel, apply_feedback, measure_demand
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_feedback import _corridor_tracks, route_transaction
from verilog2tc.tc_layout_quality import measure_physical_layout
from verilog2tc.tc_macro_experiment import _read_placement
from verilog2tc.tc_physical_geometry import capture_geometry
from verilog2tc.tc_physical_macro import build_macro_tree
from verilog2tc.tc_skeleton_experiment import _render_board
from verilog2tc.tc_structure import recognize
from verilog2tc.tc_topology import analyze_nets
from verilog2tc.tc_topology_layout import _label_wires, _route_positions


def corridor_fixture(config, *, roomy=False):
    graph = TCNetlist("corridor_roomy" if roomy else "corridor_narrow")
    a, b = (graph.cc_input(1, name) for name in ("a", "b"))
    left = (graph.not1(a), graph.not1(b))
    right = tuple(graph.not1(node) for node in left)
    outputs = tuple(graph.cc_output(node, 1, f"y{index}") for index, node in enumerate(right))
    xpos = 40 if roomy else 30
    xy = {a:(0, 0), b:(0, 16), left[0]:(24, 0), left[1]:(24, 16),
          right[0]:(xpos, 16), right[1]:(xpos, 0), outputs[0]:(72, 0), outputs[1]:(72, 16)}
    nets = analyze_nets(graph)
    recognition = recognize(graph, nets)
    tree = build_macro_tree(graph, recognition, ungrouped=True)
    wires, _ = _route_positions(graph, xy, {}, config)
    wires = _label_wires(graph, xy, {}, wires)
    baseline = _render_board(graph, {}, tree, xy, {node:0 for node in xy}, wires, recognition, config)
    moving = right + outputs if roomy else right
    channel = MacroChannel("parallel-corridor", 0, frozenset(left), frozenset(moving),
                           26, xpos-2, (2, 14))
    # These two physically independent nets have overlapping interval requests.
    required = {left[0]:(2, 14), left[1]:(3, 13)}
    return graph, baseline, tree, recognition, nets, channel, required


def routed_corridor_change(config, *, roomy=False, allowance=48000):
    graph, baseline, tree, recognition, nets, channel, required = corridor_fixture(config, roomy=roomy)
    fixed = _read_placement(graph, baseline)
    xy, rotations, wires = fixed
    before = measure_demand(channel, nets, capture_geometry(graph, xy, rotations, wires), wires, required)
    delta = -before.contraction if roomy else before.expansion
    updated, change, spacing = apply_feedback(config, (channel,), channel, before, xy, delta=delta)
    narrowed = replace(channel, high=channel.high+change)
    after = measure_demand(narrowed, nets, capture_geometry(graph, updated, rotations, []), [], required)
    tracks = _corridor_tracks(narrowed, after, required) if not roomy else {}
    board, trace = route_transaction(graph, baseline, tree, recognition, nets, config, fixed,
                                     updated, tracks, allowance=allowance)
    report = {"before_demand": asdict(before), "after_demand": asdict(after), "scope_updates": spacing,
              "changed_coordinates": {node: [xy[node], updated[node]] for node in xy if xy[node] != updated[node]},
              "transaction": trace, "rolled_back": board is None,
              "before_metrics": measure_physical_layout(graph, baseline),
              "after_metrics": measure_physical_layout(graph, board) if board else None}
    return graph, baseline, board, report


def mixed_cases():
    from verilog2tc.tc_ir import TCNetlist

    first = TCNetlist("mixed_shared_select")
    a, b = (first.cc_input(8, value) for value in ("a", "b"))
    select = first.cc_input(1, "select")
    add = first.add(a, b, 8)
    logic = first.andw(a, b, 8)
    chosen = first.mux(select, add, logic, 8)
    first.cc_output(first.xorw(chosen, a, 8), 8, "res")

    second = TCNetlist("mixed_split_join")
    data = second.cc_input(8, "data")
    enable = second.cc_input(1, "enable")
    left, right = (second.slice(data, base, 4) for base in (0, 4))
    merged = second.add(left, right, 4)
    folded = second.xorw(left, merged, 4)
    second.cc_output(second.mux(enable, merged, folded, 4), 4, "q")
    return (first, second)

