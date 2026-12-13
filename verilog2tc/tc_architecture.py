"""Physical test controls and readback of a standalone architecture board."""

from .tc_geometry import check_geometry, footprint, transform
from .tc_primitives import DECODER_PIN
from .tc_validation import extract_netlist
from .tc_workshop import check_canvas


def test_device(component, *, keep_pin):
    """Map a logical interface onto a real control or probe, preserving its label."""
    kind = component["kind"]
    if kind not in ("cc_input", "cc_output"):
        return component
    bit = component["word_size"] == 1
    if kind == "cc_input":
        device = "push_button" if bit else "constant"
    else:
        device = "probe_wire_bit" if bit else "probe_wire_word"
    result = dict(component, kind=device, settings=[0], ui_order=0)
    if device == "constant":
        result["custom_string"] = "0"
    if keep_pin:
        before = footprint(kind, component["pos"], component["rot"])
        after = footprint(device, (0, 0), component["rot"])
        pin, offset = ((before.output, after.output) if kind == "cc_input"
                       else (before.inputs[0], after.inputs[0]))
        result["pos"] = transform((-offset[0], -offset[1]), pin)
    return result


def read_architecture(graph, board, *, ignore_bodies=False):
    """Extract real pin connectivity, treating manual controls as simulation inputs."""
    if board["custom_id"] != 0 or board["dependencies"]:
        raise AssertionError("Expected a standalone flat architecture board")
    from .tc_ram import decode_ram
    board = decode_ram(board)
    parts = board["components"]
    geometry = check_geometry(parts, board["wires"], allow_diagonal=True, ignore_bodies=ignore_bodies)
    check_canvas(parts, board["wires"], shapes=geometry.footprints, target="architecture")
    logical = []
    physical_nodes = [n for n in graph.nodes if n["kind"] != DECODER_PIN]
    for n, c in zip(physical_nodes, parts, strict=True):
        if n["kind"] in ("cc_input", "cc_output"):
            expected = test_device(dict(c, kind=n["kind"], word_size=n["bits"],
                                        custom_string=n["custom_string"]), keep_pin=False)
            if c != expected or c["user_label"] != n["label"]:
                raise AssertionError(f"Architecture device mismatch at {n['label']}")
            # Only abstract the test stimulus. The extraction below uses the
            # decoded device pins, widths, wire endpoints and actual loads.
            c = dict(c, kind=n["kind"], settings=n["settings"], custom_string=n["custom_string"])
        logical.append(c)
    actual = extract_netlist({**board, "components": logical}, geometry, graph.name)
    if actual.nodes != graph.nodes:
        raise AssertionError("Architecture readback LVS mismatch")
    return actual, geometry

