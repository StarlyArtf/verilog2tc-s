"""Connectivity- and port-driven placement of recognized functional macros."""

from collections import defaultdict
import math
from statistics import median

from .tc_primitives import PIN_LAYOUT


def _weighted_median(values):
    ordered = sorted(values)
    if not ordered:
        return None
    total = sum(weight for _, weight in ordered)
    running = 0
    for value, weight in ordered:
        running += weight
        if running * 2 >= total:
            return value
    return ordered[-1][0]


def place_macros(grammar, structure, boxes, *, compact=False, orientation="wide", schematic=False, row_limit=None):
    """Place child macro boxes by real connectivity while preserving each box."""
    if not boxes:
        from .tc_floorplan import Box
        return Box({})
    if len(boxes) == 1:
        return boxes[0]

    graph = grammar.graph
    recognition = grammar.recognition
    box_nodes = [set(box.slots) for box in boxes]
    node_to_box = {node: index for index, nodes in enumerate(box_nodes) for node in nodes}
    edges = []
    for net in recognition.nets.values():
        source = node_to_box.get(net.id)
        if source is None:
            continue
        for pin in net.sinks:
            target = node_to_box.get(pin.node)
            if target is None or target == source:
                continue
            weight = max(1, net.width) * (3 if net.priority >= 3 else 2 if net.priority == 2 else 1)
            edges.append((source, target, net, pin, weight))

    data_edges = [
        edge for edge in edges
        if not edge[2].feedback and edge[2].role not in {"CLOCK", "RESET", "CONSTANT"}
    ]
    levels = [0] * len(boxes)
    for _ in range(len(boxes)):
        changed = False
        for source, target, _, _, _ in data_edges:
            candidate = levels[source] + 1
            if candidate > levels[target]:
                levels[target] = candidate
                changed = True
        if not changed:
            break

    incoming = defaultdict(list)
    for edge in edges:
        if edge[0] != edge[1]:
            incoming[edge[1]].append(edge)

    original_order = sorted(range(len(boxes)), key=lambda index: (
        boxes[index].bounds[1], boxes[index].bounds[0], index))
    rank = {index: position for position, index in enumerate(original_order)}
    control = [
        index for index, nodes in enumerate(box_nodes)
        if nodes and all(node in recognition.control for node in nodes)
    ]
    if len(control) == len(boxes):
        control = []
    control_set = set(control)
    staged = [
        sorted((index for index in range(len(boxes))
                if levels[index] == level and index not in control_set),
               key=lambda index: (rank[index], index))
        for level in sorted(set(levels))
    ]
    staged = [stage for stage in staged if stage]

    from .tc_floorplan import Box
    result = Box({})
    placed = {}
    stage_boxes = []
    for stage in staged:
        members = [boxes[index] for index in stage]
        stage_box = grammar.aspect_grid(
            members, aspect=1.0 if schematic else (2.0 if orientation == "wide" else 0.5),
            column_major=orientation != "wide",
        )
        stage_boxes.append((stage, stage_box))

    # Preserve dependency-stage order but fold long macro chains into rows.
    # This is macro-level legalization, not leaf repacking.
    maximum_stage = max(box.width for _, box in stage_boxes)
    row_width = max(maximum_stage, math.ceil(math.sqrt(max(1, len(graph.nodes))*1.2)))
    if row_limit is not None:
        row_width = max(maximum_stage, row_limit)
    x_cursor = row_y = row_height = 0
    gap = 0 if compact else 1
    for stage, stage_box in stage_boxes:
        if (not schematic or row_limit is not None) and x_cursor and x_cursor + stage_box.width > row_width:
            x_cursor = 0
            row_y += row_height + gap
            row_height = 0
        preferred = []
        for index in stage:
            for source, _, net, sink, weight in incoming[index]:
                if source not in placed or net.id not in result.slots:
                    continue
                source_kind = graph.nodes[net.id]["kind"]
                source_dy = PIN_LAYOUT[source_kind][1][1]
                target_kind = graph.nodes[sink.node]["kind"]
                _, target_dy = PIN_LAYOUT[target_kind][0][sink.index]
                origin = (result.slots[net.id][1] + source_dy
                          - (stage_box.slots[sink.node][1] + target_dy))
                preferred.append((origin, weight))
        desired = _weighted_median(preferred)
        y = max(row_y, desired if desired is not None else row_y)
        result.insert(stage_box, x_cursor, y)
        for index in stage:
            placed[index] = index
        x_cursor += stage_box.width + gap
        row_height = max(row_height, y - row_y + stage_box.height)

    # Control-only macros attach above the data stage they predominantly serve.
    skyline = {}
    for index in control:
        box = boxes[index]
        targets = [target for source, target, _, _, _ in edges if source == index]
        consumer = min(targets, key=lambda value: (rank[value], value)) if targets else next(
            (value for value in original_order if value != index), None)
        if schematic:
            anchor = min((result.slots[node][0] for node in box_nodes[consumer]
                          if node in result.slots), default=0) if consumer is not None else 0
            if row_limit is None:
                result.insert(box, anchor, result.bounds[1] - box.height - 1)
            else:
                # Independent control regions can share a row above their
                # consumers. Stacking every control above the global minimum
                # makes the last control span the entire folded placement.
                columns = range(anchor, anchor + box.width)
                top = min(skyline.get(x, 0) for x in columns) - box.height - 1
                result.insert(box, anchor, top)
                skyline.update(dict.fromkeys(columns, top))
        elif consumer is None or consumer not in result.frames:
            result.insert(box, 0, result.bounds[1] - box.height - 1)
        else:
            anchor = min((result.slots[node] for node in box_nodes[consumer]), default=(x_cursor, 0))
            result.insert(box, max(0, anchor[0]), anchor[1] - box.height - 1)

    result.guides.append({
        "kind": "macro_connectivity",
        "orientation": orientation,
        "compact": compact,
        "levels": [[int(index) for index in stage] for stage in staged],
        "edges": [
            {"source": int(source), "target": int(target), "net": int(net.id),
             "role": net.role, "width": int(net.width), "weight": int(weight)}
            for source, target, net, _, weight in edges
        ],
    })
    return result
