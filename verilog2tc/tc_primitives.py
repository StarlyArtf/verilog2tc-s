"""
Verified Turing Complete v16 component metadata:
  - COMPONENT_KINDS (exact enum index table for v16 binary format)
  - PIN_LAYOUT: rot=0 (in_pins_list, out_pin)
  - BODY_BOX: rot=0 inclusive (x0, x1, y0, y1) keepout box
  - EXTRA_KEEPOUT: unused auxiliary pins (e.g., add carry-in/carry-out)
  - GATE_VARIANT_KINDS: primitives that use gate_variant=0, delay_variant=-1
  - BIT_OUTPUT_KINDS: primitives whose output wire is always 1-bit regardless of word_size
"""

from typing import NamedTuple

from .tc_ram import WIDTHS as RAM_WIDTHS

COMPONENT_KINDS = [
    "none", "off", "on", "not_bit", "and_bit", "and_3_bit", "nand_bit",
    "or_bit", "or_3_bit", "nor_bit", "xor_bit", "xnor_bit", "switch_bit",
    "delay_line_bit", "register_bit", "full_adder", "maker_bit_8", "splitter_bit_8",
    "not_word", "or_word", "and_word", "nand_word", "nor_word", "xor_word",
    "xnor_word", "switch_word", "equal", "less_u", "less_s", "neg", "add",
    "mul", "div", "lsl", "lsr", "rol", "ror", "asr", "counter", "register_word",
    "level_output_8_pin", "level_delay_gate", "mux_word", "decoder_1", "decoder_2",
    "decoder_3", "constant", "splitter_word_2", "maker_word_2", "clz",
    "register_word_config", "probe_wire_asm", "push_button", "pipelined_load_port",
    "load_port", "delay_line_word", "store_port", "ctz", "cc_level_output",
    "level_gate", "level_input_1_pin", "level_input_word", "level_input_switched",
    "level_input_2_pin", "level_input_3_pin", "level_input_4_pin", "mux_bit",
    "deleted_17", "level_output_1_pin", "level_output_word", "level_output_switched",
    "deleted_2", "deleted_3", "level_output_2_pin", "level_output_3_pin",
    "level_output_4_pin", "deleted_18", "level_output_counter", "custom",
    "cc_input", "cc_input_buffer", "cc_output", "probe_memory_bit",
    "probe_memory_word", "probe_wire_bit", "probe_wire_word", "deleted_20",
    "halt", "deleted_1", "segment_display", "static_value", "screen", "time",
    "input_event", "static_eval", "verilog_input", "verilog_output",
    "maker_word_4", "maker_word_8", "splitter_word_4", "splitter_word_8",
    "static_indexer", "deleted_7", "deleted_8", "inc", "deleted_19",
    "cc_level_input", "deleted_9", "mod", "splitter_bit_2", "splitter_bit_4",
    "maker_bit_2", "maker_bit_4", "deleted_10", "concatenator_2",
    "concatenator_4", "concatenator_8", "static_indexer_config", "ram",
    "delay_line_word_config", "deleted_11", "deleted_12", "deleted_13",
    "deleted_14", "deleted_15",
]

INIT_DATA_KINDS = [
    "zeroes", "assembler", "punch_card", "file", "hex_editor", "persistent",
]

DIRECTIONS = [
    (1, 0), (1, 1), (0, 1), (-1, 1),
    (-1, 0), (-1, -1), (0, -1), (1, -1),
]

KIND_TO_IDX = {k: i for i, k in enumerate(COMPONENT_KINDS)}
INIT_TO_IDX = {k: i for i, k in enumerate(INIT_DATA_KINDS)}
DIR_TO_IDX = {d: i for i, d in enumerate(DIRECTIONS)}

# Verified rot=0 pin offsets: kind -> ([in0, in1, ...], out)
DECODER_PINS = {
    "decoder_1": ((1, 0), (1, 1)),
    "decoder_2": tuple((1, y) for y in range(-1, 3)),
    "decoder_3": tuple((1, y) for y in range(-3, 5)),
}
DECODER_PIN = "decoder_pin"  # Logical wire identity only, never serialized.


def wire_inputs(node):
    return () if node["kind"] == DECODER_PIN else node["inputs"]


PIN_LAYOUT: dict[str, tuple[list[tuple[int, int]], tuple[int, int]]] = {
    "decoder_1":       ([(-1, 0)], (1, 0)),
    "decoder_2":       ([(-1, -1)], (1, -1)),
    "decoder_3":       ([(-1, -2), (0, -4)], (1, -3)),
    DECODER_PIN:       ([], (0, 0)),

    # IO & Constants
    "cc_input":       ([], (3, 0)),
    "cc_output":      ([(-3, 0)], (0, 0)),
    "constant":       ([], (3, 0)),
    "off":            ([], (1, 0)),
    "on":             ([], (1, 0)),

    # Bit-level wiring (slice / concat)
    "static_indexer": ([(-2, 0)], (2, 0)),
    "concatenator_2": ([(-1, -1), (-1, 0)], (1, 0)),

    "sram_bank": ([], (0, 0)),
    "sram_read": ([(-15, -1), (-15, 0)], (16, -1)),
    "sram_write": ([(-15, -1), (-15, 0), (-15, 1)], (0, 0)),
    "sram": ([(-15, -13), (-15, -12), (-15, -11), (-15, -10), (-15, -9)], (16, -13)),
    # Storage & Control (register, counter, mux, switch)
    "register_word":  ([(-3, -1), (-3, 0)], (3, 0)),   # [we, data] -> q
    "register_bit":   ([(-3, -1), (-3, 0)], (3, 0)),   # [we, data] -> q
    "counter":        ([(-3, -1), (-3, 0)], (3, 0)),   # [overwrite_en, overwrite_val] -> q
    "mux_word":       ([(-1, -1), (-1, 0), (-1, 1)], (2, 0)),  # [sel, in0, in1] -> out
    "mux_bit":        ([(-1, -1), (-1, 0), (-1, 1)], (2, 0)),  # [sel, in0, in1] -> out
    "switch_word":    ([(0, 1), (-1, 0)], (2, 0)),     # [enable, data] -> out
    "switch_bit":     ([(0, 1), (-1, 0)], (2, 0)),     # [enable, data] -> out

    # Arithmetic & Compare (add, mul, div, mod, less_s, less_u, equal, inc, neg)
    "add":            ([(-1, -1), (-1, 1)], (2, 0)),
    "mul":            ([(-1, -1), (-1, 1)], (2, 0)),
    "div":            ([(-1, -1), (-1, 1)], (2, 0)),
    "mod":            ([(-1, -1), (-1, 1)], (2, 0)),
    "less_s":         ([(-1, -1), (-1, 1)], (2, 0)),
    "less_u":         ([(-1, -1), (-1, 1)], (2, 0)),
    "equal":          ([(-1, -1), (-1, 1)], (2, 0)),
    "inc":            ([(-1, 0)], (2, 0)),
    "neg":            ([(-1, 0)], (2, 0)),

    # Bit-count & Shift / Rotate (clz, ctz, ror, asr, lsr, rol, lsl)
    "clz":            ([(-1, 0)], (2, 0)),
    "ctz":            ([(-1, 0)], (2, 0)),
    "ror":            ([(-1, -1), (-1, 1)], (2, 0)),
    "asr":            ([(-1, -1), (-1, 1)], (2, 0)),
    "lsr":            ([(-1, -1), (-1, 1)], (2, 0)),
    "rol":            ([(-1, -1), (-1, 1)], (2, 0)),
    "lsl":            ([(-1, -1), (-1, 1)], (2, 0)),

    # Word-level Bitwise (and, or, not, nand, nor, xnor, xor)
    "and_word":       ([(-1, -1), (-1, 1)], (2, 0)),
    "or_word":        ([(-1, -1), (-1, 1)], (2, 0)),
    "not_word":       ([(-1, 0)], (2, 0)),
    "nand_word":      ([(-1, -1), (-1, 1)], (2, 0)),
    "nor_word":       ([(-1, -1), (-1, 1)], (2, 0)),
    "xnor_word":      ([(-1, -1), (-1, 1)], (2, 0)),
    "xor_word":       ([(-1, -1), (-1, 1)], (2, 0)),

    # Bit-level Logic (and, or, not, nand, nor, xnor, xor, 3-input)
    "and_bit":        ([(-1, -1), (-1, 1)], (2, 0)),
    "or_bit":         ([(-1, -1), (-1, 1)], (2, 0)),
    "not_bit":        ([(-1, 0)], (2, 0)),
    "nand_bit":       ([(-1, -1), (-1, 1)], (2, 0)),
    "nor_bit":        ([(-1, -1), (-1, 1)], (2, 0)),
    "xnor_bit":       ([(-1, -1), (-1, 1)], (2, 0)),
    "xor_bit":        ([(-1, -1), (-1, 1)], (2, 0)),
    "and_3_bit":      ([(-1, -1), (-1, 0), (-1, 1)], (2, 0)),
    "or_3_bit":       ([(-1, -1), (-1, 0), (-1, 1)], (2, 0)),
}

# Verified rot=0 inclusive body bounding boxes (x0, x1, y0, y1)
BODY_BOX: dict[str, tuple[int, int, int, int]] = {
    "decoder_1":       (0, 0, 0, 1),
    "decoder_2":       (0, 0, -1, 2),
    "decoder_3":       (0, 0, -3, 4),
    DECODER_PIN:       (0, 0, 0, 0),  # The pin has no body; footprint handles it.
    "cc_input":       (-2, 2, -2, 2),
    "cc_output":      (-2, 2, -2, 2),
    "constant":       (-2, 2, -1, 1),
    "off":            (0, 0, 0, 0),
    "on":             (0, 0, 0, 0),
    "static_indexer": (-1, 1, -1, 1),
    "concatenator_2": (0, 0, -1, 0),
    "sram_bank": (-14, 14, -8, 8),
    "sram_read": (-14, 15, -1, 0),
    "sram_write": (-14, 14, -1, 1),
    "sram":           (-14, 15, -13, 8),
    "register_word":  (-2, 2, -1, 1),
    "register_bit":   (-2, 2, -1, 1),
    "counter":        (-2, 2, -1, 1),
    "switch_word":    (0, 1, -1, 0),
    "switch_bit":     (0, 1, -1, 0),
}
# All standard 2x3 ALU / logic / mux / shift / bitcount gates share body (0, 1, -1, 1)
for _k in PIN_LAYOUT:
    BODY_BOX.setdefault(_k, (0, 1, -1, 1))

# Unused auxiliary pins that MUST be kept clear of all wires!
EXTRA_KEEPOUT: dict[str, list[tuple[int, int]]] = {
    "add": [(0, -2), (1, -2), (0, 2), (1, 2)],  # carry-in / carry-out
}

# Components whose gate_variant=0, delay_variant=-1 in TC v16
GATE_VARIANT_KINDS = {
    "add", "mul", "div", "mod", "clz", "ctz", "inc", "neg",
    "less_u", "less_s", "equal", "lsl", "lsr", "asr", "rol", "ror",
}

# Components whose output wire width is ALWAYS 1 bit even when word_size > 1
BIT_OUTPUT_KINDS = {
    "equal", "less_u", "less_s",
    "and_bit", "or_bit", "not_bit", "nand_bit", "nor_bit", "xnor_bit", "xor_bit",
    "and_3_bit", "or_3_bit", "mux_bit", "register_bit", "switch_bit", "off", "on",
}

# Sequential (stateful, breaks combinational loops) components
SEQ_KINDS = {"register_word", "register_bit", "counter"}


class StatePorts(NamedTuple):
    """Inputs before write_start are asynchronous dependencies of the output."""
    write_start: int
    write_data: int


STATE_PORTS = {kind: StatePorts(write_start=0, write_data=1) for kind in SEQ_KINDS}
STATE_PORTS["sram_write"] = StatePorts(write_start=0, write_data=2)
STATE_PORTS["sram"] = StatePorts(write_start=2, write_data=4)


def live_inputs(node):
    if node["kind"] == "sram_read" and len(node["settings"]) > 1:
        return ()  # Pipelined DRAM samples its address at the clock edge.
    ports = STATE_PORTS.get(node["kind"])
    return node["inputs"] if ports is None else node["inputs"][:ports.write_start]


def latched_input(node, index):
    return index >= len(live_inputs(node))


# Maximum TC-native data width by component family. These limits are used on
# physical signals only; compiler-wide logical values may be split across them.
PHYSICAL_WIDTH_LIMITS = {
    "constant": 64,
    "static_indexer": 64,
    "concatenator_2": 64,
    "cc_input": 64,
    "cc_output": 64,
    "sram": max(RAM_WIDTHS),
    "sram_bank": max(RAM_WIDTHS),
    "sram_read": max(RAM_WIDTHS),
    "sram_write": max(RAM_WIDTHS),
    "register_word": 64,
    "register_bit": 1,
    "counter": 64,
    "mux_word": 64,
    "mux_bit": 1,
    "switch_word": 64,
    "switch_bit": 1,
    "add": 64,
    "mul": 64,
    "div": 64,
    "mod": 64,
    "inc": 64,
    "neg": 64,
    "equal": 64,
    "less_u": 64,
    "less_s": 64,
    "clz": 64,
    "ctz": 64,
    "lsl": 64,
    "lsr": 64,
    "asr": 64,
    "rol": 64,
    "ror": 64,
    "and_word": 64,
    "or_word": 64,
    "not_word": 64,
    "nand_word": 64,
    "nor_word": 64,
    "xnor_word": 64,
    "xor_word": 64,
    "and_bit": 1,
    "or_bit": 1,
    "not_bit": 1,
    "nand_bit": 1,
    "nor_bit": 1,
    "xnor_bit": 1,
    "xor_bit": 1,
    "and_3_bit": 1,
    "or_3_bit": 1,
    "on": 1,
    "off": 1,
}


def physical_width_limit(kind: str) -> int:
    if kind in DECODER_PINS:
        return int(kind.rsplit("_", 1)[1])
    try:
        return PHYSICAL_WIDTH_LIMITS[kind]
    except KeyError as error:
        raise ValueError(f"No physical width capability for component kind {kind!r}") from error


class TargetCapabilities:
    """Capabilities of the native v16 components supported by this compiler."""

    format_version = 16
    rotations = (0, 1, 2, 3)

    def supports_component(self, kind, parameters):
        if (kind not in PIN_LAYOUT or kind == DECODER_PIN
                or parameters.get("rotation", 0) not in self.rotations):
            return False
        width = parameters.get("width", 1)
        if kind in ("sram", "sram_bank", "sram_read", "sram_write"):
            return width in RAM_WIDTHS and not parameters.get("rotation", 0)
        if kind in DECODER_PINS:
            return width == physical_width_limit(kind)
        return 1 <= width <= physical_width_limit(kind)

    def supports_port_width(self, kind, port, width, *, word_width=None):
        if kind not in PIN_LAYOUT or kind == DECODER_PIN:
            return False
        if kind in DECODER_PINS:
            if isinstance(port, int):
                return (port == 0 and width == physical_width_limit(kind)
                        or kind == "decoder_3" and port == 1 and width == 1)
            return port == "output" and width == 1
        limit = physical_width_limit(kind)
        if port == "output":
            if kind == "cc_output":
                return False
            expected = 1 if kind in BIT_OUTPUT_KINDS else word_width
        elif isinstance(port, int) and 0 <= port < len(PIN_LAYOUT[kind][0]):
            if kind == "sram":
                expected = (1, 32, 1, 32, word_width)[port]
            elif kind in ("sram_read", "sram_write"):
                expected = (1, 32, word_width)[port]
            elif port == 0 and (kind in SEQ_KINDS or kind.startswith(("mux_", "switch_"))):
                expected = 1
            elif kind in {"static_indexer", "concatenator_2"} or (
                port == 1 and kind in {"lsl", "lsr", "asr", "rol", "ror"}
            ):
                expected = None
            else:
                expected = word_width
        else:
            return False
        return 1 <= width <= limit and (expected is None or width == expected)

    def supports_operation(self, kind, operands, result, *, offset=0):
        if kind == "concatenator_2":
            return len(operands) == 2 and sum(operands) == result and self.supports_concat(*operands)
        if kind == "static_indexer":
            return len(operands) == 1 and self.supports_slice(operands[0], offset, result)
        if kind in {"equal", "less_u", "less_s"}:
            word_width = operands[0] if operands else 0
        else:
            word_width = result
        return (
            self.supports_component(kind, {"width": word_width})
            and len(operands) == len(PIN_LAYOUT[kind][0])
            and self.supports_port_width(kind, "output", result, word_width=word_width)
            and all(self.supports_port_width(kind, pin, width, word_width=word_width)
                    for pin, width in enumerate(operands))
        )

    def supports_concat(self, lo_width, hi_width):
        return lo_width > 0 and hi_width > 0 and (
            lo_width + hi_width <= physical_width_limit("concatenator_2")
        )

    def supports_slice(self, source_width, offset, width):
        return 0 < width <= source_width <= physical_width_limit("static_indexer") and (
            0 <= offset <= source_width - width
        )

    def legal_chunk_widths(self, operation):
        families = {"sub": ("add", "neg"), "port": ("cc_input", "cc_output")}
        limit = min(physical_width_limit(kind) for kind in families.get(operation, (operation,)))
        return tuple(range(limit, 0, -1))

    def chunk_plan(self, width, operation):
        if width < 1:
            raise ValueError(f"Invalid logical width {width}")
        limit = self.legal_chunk_widths(operation)[0]
        return tuple((offset, min(limit, width - offset)) for offset in range(0, width, limit))

    def supports_custom_port(self, width):
        return self.supports_component("cc_input", {"width": width}) and (
            self.supports_component("cc_output", {"width": width})
        )


TARGET = TargetCapabilities()
