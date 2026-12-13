"""Extract real wire connections and compare them with the pre-layout graph."""

from .tc_geometry import BoardGeometry, check_geometry
from .tc_ir import TCNetlist
from .tc_primitives import BIT_OUTPUT_KINDS, DECODER_PIN, DECODER_PINS


def extract_netlist(
    circuit: dict, geometry: BoardGeometry, name: str = "roundtrip",
) -> TCNetlist:
    from .tc_ram import decode_ram
    decoded = decode_ram(circuit)
    if decoded is not circuit:
        circuit = decoded
        geometry = check_geometry(circuit["components"], circuit["wires"], allow_diagonal=True)
    graph = TCNetlist(name)
    point_net = {point: i for i, net in enumerate(geometry.nets) for point in net["endpoints"]}
    physical = []
    drivers = {}
    for component, shape in zip(circuit["components"], geometry.footprints, strict=True):
        kind = component["kind"]
        bits = int(kind[-1]) if kind in DECODER_PINS else component["word_size"]
        out_bits = len(DECODER_PINS[kind]) if kind in DECODER_PINS else (
            1 if kind in BIT_OUTPUT_KINDS else bits
        )
        node = graph._add(kind, bits, [], list(component["settings"]),
                          label=component["user_label"], custom_string=component["custom_string"],
                          out_bits=out_bits)
        physical.append(node)
        output_ids = graph._decoder_pins(node) if kind in DECODER_PINS else (node,)
        for output, point in zip(output_ids if shape.outputs else (), shape.outputs, strict=True):
            net = point_net.get(point)
            if net is not None:
                if net in drivers:
                    raise AssertionError(f"LVS short: outputs {drivers[net]} and {output} share net {net}")
                drivers[net] = output

    used_nets = set()
    for node, shape in zip(physical, geometry.footprints, strict=True):
        sources = []
        for index, point in enumerate(shape.inputs):
            net = point_net.get(point)
            if net not in drivers:
                raise AssertionError(f"LVS undriven component {node} pin {index} at {point}")
            used_nets.add(net)
            sources.append(drivers[net])
        graph.nodes[node]["inputs"] = sources

    remaining = set(range(len(geometry.nets))) - used_nets
    if remaining:
        raise AssertionError(f"LVS nets without loads: {sorted(remaining)[:10]}")
    graph.topo_order()
    return graph


def physical_components(components: list[dict]) -> list[dict]:
    return [component for component in components if component["kind"] != DECODER_PIN]


def layout_components(graph: TCNetlist, components: list[dict]) -> list[dict]:
    """Expand a decoded physical board to the graph's logical wire identities."""
    from .tc_geometry import footprint

    source = iter(components)
    logical = []
    for node in graph.nodes:
        if node["kind"] != DECODER_PIN:
            logical.append(next(source))
            continue
        owner = logical[node["inputs"][0]]
        shape = footprint(owner["kind"], owner["pos"], owner["rot"])
        logical.append({"kind": DECODER_PIN, "pos": shape.outputs[node["settings"][0]],
                        "rot": owner["rot"], "user_label": node["label"], "word_size": 1})
    return logical


def validate_layout(expected: TCNetlist, circuit: dict, *, ignore_bodies=False) -> BoardGeometry:
    from .tc_ram import decode_ram
    circuit = decode_ram(circuit)
    geometry = check_geometry(circuit["components"], circuit["wires"], allow_diagonal=True,
                              ignore_bodies=ignore_bodies)
    actual = extract_netlist(circuit, geometry, expected.name)
    if len(actual.nodes) != len(expected.nodes):
        raise AssertionError(f"LVS expected {len(expected.nodes)} components, got {len(actual.nodes)}")
    for expected_node, actual_node in zip(expected.nodes, actual.nodes):
        if expected_node != actual_node:
            diff = sorted(k for k in expected_node if expected_node[k] != actual_node.get(k))
            raise AssertionError(
                f"LVS component {expected_node['id']} ({expected_node['kind']}) differs in {diff}: "
                f"expected inputs {expected_node['inputs']}, got {actual_node['inputs']}"
            )
    return geometry
