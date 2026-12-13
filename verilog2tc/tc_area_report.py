"""Non-overlapping area measurements plus clearly labeled estimates."""

from .tc_topology import Net


def _wire_cells(wires):
    cells = set()
    for wire in wires:
        for a, b in zip(wire["points"], wire["points"][1:]):
            dx = (b[0] > a[0]) - (b[0] < a[0])
            dy = (b[1] > a[1]) - (b[1] < a[1])
            cells.update((a[0]+step*dx, a[1]+step*dy)
                         for step in range(abs(b[0]-a[0]) + abs(b[1]-a[1]) + 1))
    return cells


def analyze(recognition, board, geometry, trace, nets: dict[int, Net]) -> dict:
    width, height = geometry.bounds
    bounding_box_area = (width+1)*(height+1)
    footprint_cells = {point for shape in geometry.footprints for point in shape.body}
    wire_cells = _wire_cells(board["wires"])
    component_footprint_area = len(footprint_cells)
    routing_cell_area = len(wire_cells - footprint_cells)

    selected_ids = set()

    def collect(item):
        selected_ids.add(item.id)
        for child in item.children:
            collect(child)

    collect(recognition.root)
    region_estimates = []
    for item in recognition.structures:
        if (item.id not in selected_ids or len(item.nodes) < 2
                or item.kind in ("repeat", "attach", "bit_slice")):
            continue
        points = [geometry.footprints[node].body for node in item.nodes]
        member_cells = set().union(*points)
        if not member_cells:
            continue
        xs = [x for x, _ in member_cells]
        ys = [y for _, y in member_cells]
        box_area = (max(xs)-min(xs)+1)*(max(ys)-min(ys)+1)
        region_estimates.append({
            "structure_id": item.id,
            "kind": item.kind,
            "bounding_box_area": box_area,
            "occupied_footprint_area": len(member_cells),
            "bounding_dead_space_estimate": max(0, box_area-len(member_cells)),
        })

    estimated_demand = 0
    for net in nets.values():
        points = [geometry.footprints[net.id].output]
        points.extend(geometry.footprints[pin.node].inputs[pin.index] for pin in net.sinks)
        xs = [x for x, _ in points]
        ys = [y for _, y in points]
        estimated_demand += net.width * ((max(xs)-min(xs)) + (max(ys)-min(ys)))

    channel_track_cells = 0
    for channel in trace.get("channels", ()):
        channel_track_cells += len(channel.get("tracks", ()))

    return {
        "coordinate_space_area": bounding_box_area,
        "component_footprint_area": component_footprint_area,
        "routing_cell_area": routing_cell_area,
        "bounding_box_dead_space": max(0, bounding_box_area-component_footprint_area-routing_cell_area),
        "component_density": component_footprint_area/max(1, bounding_box_area),
        "estimated_routing_demand": estimated_demand,
        "actual_wire_cell_count": len(wire_cells),
        "channel_track_count_estimate": channel_track_cells,
        "region_estimates": region_estimates,
        "notes": [
            "component_footprint_area and routing_cell_area are disjoint",
            "bounding_box_dead_space excludes known component and wire cells",
            "region estimates overlap across nested structures and must not be summed",
        ],
    }
