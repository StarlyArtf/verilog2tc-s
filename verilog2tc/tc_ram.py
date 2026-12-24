"""Native v16 byte-addressed SRAM and DRAM. Ports stack above one shared memory body."""

import os
import warnings
from collections import Counter, defaultdict
from functools import lru_cache
from typing import NamedTuple

WIDTHS = (8, 16, 32, 64)
SYNC_READ_MODES = ("sram", "dram")
BANK_BYTES = 1 << 32  # Address pins carry 32-bit byte offsets.
# A load is two rows tall. A store is three. Ports execute top to bottom.
LOAD_Y, STORE_Y = -12, -10
NATIVE = {"ram", "load_port", "store_port", "pipelined_load_port"}


class WritePort(NamedTuple):
    """One byte-aligned native store port carved from a Yosys write port."""
    cell: str
    offset: int
    width: int


@lru_cache(maxsize=1)
def physical_bytes():
    """Total physical memory, independent of current free memory."""
    if os.name == "nt":
        import ctypes

        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                        ("total", ctypes.c_uint64), ("remaining", ctypes.c_uint64 * 6)]

        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise ctypes.WinError()
        return status.total
    return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")


class RamConfig(NamedTuple):
    dram: int = 0
    latency: int = 0
    little: int = 1

    def extra(self):
        return [] if self == RamConfig() else list(self)

    @classmethod
    def parse(cls, attrs, require):
        def number(key, default):
            raw = attrs.get(key, default)
            if isinstance(raw, int):
                return raw
            require(isinstance(raw, str) and raw and set(raw) <= {"0", "1"},
                    f"{key} requires a constant Verilog integer")
            return int(raw, 2)

        mode = str(attrs.get("tc_ram_type", "SRAM")).strip().upper()
        require(mode in ("SRAM", "DRAM"), "tc_ram_type must be SRAM or DRAM")
        latency = number("tc_pipeline_depth", 0)
        require(0 <= latency <= 31, "tc_pipeline_depth must be 0..31")
        require(mode == "DRAM" or not latency, "only DRAM supports nonzero tc_pipeline_depth")
        little = number("tc_little_endian", 1)
        require(little in (0, 1), "tc_little_endian must be 0 or 1")
        return cls(int(mode == "DRAM"), latency, little)


def _bits_for(value, width):
    return ["1" if value & (1 << bit) else "0" for bit in range(width)]


def _enable_conditions(mapper, bit):
    """Return signal bits that are true whenever a write-enable bit is true."""
    conditions = set()
    seen = set()

    def walk(value):
        if not isinstance(value, int):
            return
        if value in seen:
            return
        seen.add(value)
        producer = mapper.bit_to_cell.get(value)
        if producer is None:
            conditions.add(value)
            return
        _, cell = producer
        kind = cell["type"]
        connections = cell["connections"]
        if kind == "$mux":
            select = connections.get("S", [])
            active = connections.get("B", [])
            if len(select) == 1 and isinstance(select[0], int):
                conditions.add(select[0])
            if len(active) == 1:
                walk(active[0])
            return
        if kind in {"$and", "$logic_and"}:
            for pin in ("A", "B"):
                operands = connections.get(pin, [])
                if len(operands) == 1:
                    walk(operands[0])
            return
        if kind == "$reduce_and":
            for operand in connections.get("A", []):
                walk(operand)
            return
        conditions.add(value)

    walk(bit)
    return frozenset(conditions)


def _active_write_bits(mapper, bits, conditions):
    """Strip enable-guarded value/address muxes whose false branch is inert."""
    result = []

    def unwrap(value):
        if not isinstance(value, int):
            result.append(value)
            return
        producer = mapper.bit_to_cell.get(value)
        if producer is not None:
            _, cell = producer
            if cell["type"] == "$mux":
                select = cell["connections"].get("S", [])
                active = cell["connections"].get("B", [])
                outputs = cell["connections"].get("Y", [])
                if (len(select) == 1 and select[0] in conditions
                        and value in outputs and len(active) == len(outputs)):
                    unwrap(active[outputs.index(value)])
                    return
        result.append(value)

    for bit in bits:
        unwrap(bit)
    return result


def _shared_write_enables(mapper, writes):
    """Gate a contiguous mask bus once when every port shares one enable."""
    if len(writes) < 2:
        return [None] * len(writes)
    conditions = [
        _enable_conditions(mapper, mapper.cells[port.cell]["connections"]["EN"][port.offset])
        for port in writes
    ]
    common = set.intersection(*(set(item) for item in conditions))
    if len(common) != 1:
        return [None] * len(writes)
    common_bit = next(iter(common))
    unique = []
    for item in conditions:
        remaining = set(item) - common
        if len(remaining) != 1:
            return [None] * len(writes)
        unique.append(next(iter(remaining)))
    if not all(isinstance(bit, int) for bit in unique):
        return [None] * len(writes)
    if unique != list(range(unique[0], unique[0] + len(unique))):
        return [None] * len(writes)

    graph = mapper.g
    shared = mapper.resolve_bits([common_bit], 1)
    mask = mapper.resolve_bits(unique, len(unique))
    gated = graph.switch(shared, mask, bits=len(unique))
    return [graph.slice(gated, index, 1) for index in range(len(unique))]


def _write_chunks(name, cell_name, write, width):
    """Group equal write enables into byte-aligned native store-port widths.

    Yosys emits one EN bit per data bit. A byte or word mask therefore appears
    as repeated enable bits separated by constant-zero bits. Keeping those
    ranges intact lets the native RAM update only the selected bytes.
    """
    enable = write["connections"]["EN"]
    if len(enable) != width:
        raise ValueError(f"RAM {name}: inconsistent write enable width")

    runs = []
    for start in range(0, width, 8):
        block = enable[start:start + 8]
        token = block[0]
        if any(bit != token for bit in block):
            raise ValueError(
                f"RAM {name}: write mask at bits {start + 7}:{start} is not "
                "byte-aligned; per-bit masked writes are unsupported"
            )
        if token == "0":
            continue
        if token in {"x", "z"}:
            raise ValueError(f"RAM {name}: unknown write enable at bits {start + 7}:{start}")
        if runs and runs[-1][1] + runs[-1][2] == start and runs[-1][0] == token:
            runs[-1] = (token, runs[-1][1], runs[-1][2] + 8)
        else:
            runs.append((token, start, 8))

    chunks = []
    for _, offset, length in runs:
        remaining = length
        while remaining:
            chunk_width = max(width for width in WIDTHS if width <= remaining)
            chunks.append(WritePort(cell_name, offset, chunk_width))
            offset += chunk_width
            remaining -= chunk_width
    return chunks


def pipeline_outputs(mapper, name, reads, latency):
    """Absorb only exclusive, unconditional DFF chains. Never remove a visible tap."""
    outputs = {key: cell["connections"]["DATA"] for key, cell in reads}
    if not latency:
        return outputs
    uses = Counter()
    for cell in mapper.cells.values():
        for pin, bits in cell["connections"].items():
            if cell.get("port_directions", {}).get(pin) == "input":
                uses.update(bits)
    for port in mapper.mod["ports"].values():
        if port["direction"] == "output":
            uses.update(port["bits"])
    dffs = {tuple(c["connections"]["D"]): (k, c) for k, c in mapper.seq_cells
            if c["type"] == "$dff"}
    absorbed = set()
    for key, bits in outputs.items():
        chain = []
        for _ in range(latency):
            pair = dffs.get(tuple(bits))
            if not pair or any(uses[b] != 1 for b in bits):
                break
            reg, cell = pair
            pins = cell["connections"]
            if mapper.nonzero_init_bits.intersection(pins["Q"]):
                raise ValueError(f"RAM {name}: pipeline requires zero initialization")
            if not any(p["direction"] == "input" and p["bits"] == pins["CLK"]
                       for p in mapper.mod["ports"].values()):
                raise ValueError(f"RAM {name}: pipeline requires a direct clock input")
            chain.append(reg)
            bits = pins["Q"]
        if len(chain) == latency:
            outputs[key] = bits
            absorbed.update(chain)
        elif chain:
            raise ValueError(f"RAM {name}: expected {latency} exclusive read registers, got {len(chain)}")
        else:
            warnings.warn(f"RAM {name}: no matching read registers. Native DRAM adds {latency} "
                          "cycles relative to RTL. Use an explicit read pipeline for --verify.",
                          UserWarning, stacklevel=3)
    mapper.seq_cells = [(k, c) for k, c in mapper.seq_cells if k not in absorbed]
    mapper.mapped_cells.update(absorbed)
    return outputs


def infer_pipeline_depth(mapper, reads):
    """Return the common removable read-register stages, capped at 31.

    A native DRAM has one pipeline depth for every read port.  Only plain,
    exclusive $dff stages can move into it without exposing an intermediate
    tap, changing reset behavior, or altering the RTL's total read latency.
    """
    if not reads:
        return 0
    uses = Counter()
    for cell in mapper.cells.values():
        for pin, bits in cell["connections"].items():
            if cell.get("port_directions", {}).get(pin) == "input":
                uses.update(bits)
    for port in mapper.mod["ports"].values():
        if port["direction"] == "output":
            uses.update(port["bits"])
    dffs = {tuple(pair[1]["connections"]["D"]): pair for pair in mapper.seq_cells
            if pair[1]["type"] == "$dff"}
    depths = []
    for _, read in reads:
        bits = read["connections"]["DATA"]
        depth = 0
        for _ in range(31):
            pair = dffs.get(tuple(bits))
            if pair is None or any(uses[bit] != 1 for bit in bits):
                break
            cell = pair[1]
            pins = cell["connections"]
            if mapper.nonzero_init_bits.intersection(pins["Q"]):
                break
            if not any(port["direction"] == "input" and port["bits"] == pins["CLK"]
                       for port in mapper.mod["ports"].values()):
                break
            depth += 1
            bits = pins["Q"]
        depths.append(depth)
    return min(depths) if all(depths) else 0


def sync_read_mode_for(mapper, name):
    """Resolve a memory's mode from explicit per-array selection."""
    overrides = getattr(mapper, "sync_read_overrides", {})
    for key in (f"{mapper.module_name}.{name}", name):
        if key in overrides:
            return overrides[key]
    return "sram"


def memory_ports(mapper):
    """Validate the Yosys proc-level memory cells before mapping their output bits."""
    grouped = defaultdict(lambda: defaultdict(list))
    for name, cell in mapper.cells.items():
        kind = cell["type"]
        if not kind.startswith("$mem"):
            continue
        mem = cell["parameters"].get("MEMID", "").removeprefix("\\")
        if kind not in {"$memrd", "$memrd_v2", "$memwr", "$memwr_v2", "$meminit", "$meminit_v2"}:
            raise ValueError(f"RAM {mem}: unsupported Yosys cell {kind}")
        grouped[mem][kind.removesuffix("_v2")].append((name, cell))

    result = []
    for name, ports in grouped.items():
        def require(ok, detail):
            if not ok:
                raise ValueError(f"RAM {name}: {detail}")

        desc = mapper.mod.get("memories", {}).get(name)
        require(desc is not None, "missing declaration")
        width, depth = desc["width"], desc["size"]
        require(width in WIDTHS, "expected an 8, 16, 32 or 64 bit word")
        require(desc["start_offset"] == 0 and depth > 0 and not depth & (depth-1),
                "requires zero-based power-of-two depth")
        require(depth * (width//8) <= physical_bytes(), "capacity exceeds host physical memory")
        attrs = desc.get("attributes", {})
        config = RamConfig.parse(attrs, require)
        reads, writes = ports["$memrd"], ports["$memwr"]
        require(reads, "expected at least one read port")
        for _, init in ports["$meminit"]:
            require(set(init["connections"]["DATA"]) == {"0"}, "only zero initialization is supported")
        for _, read in reads:
            require(int(read["parameters"]["CLK_ENABLE"], 2) == 0 and
                    read["connections"]["EN"] in (["x"], ["1"]),
                    "requires an unconditional asynchronous read")
        # Yosys assigns increasing PORTIDs in priority order. Independent
        # processes have unspecified collisions; break ties by PORTID.
        if len(writes) > 1:
            def port_id(pair):
                return int(pair[1]["parameters"].get("PORTID", "0"), 2)
            writes.sort(key=port_id)
            ids = [port_id(pair) for pair in writes]
            require(len(set(ids)) == len(ids), "duplicate write PORTID")
            for idx, (_, cell) in zip(ids, writes):
                mask = int(cell["parameters"].get("PRIORITY_MASK") or "0", 2)
                require(mask.bit_length() <= idx, "invalid write priority mask")
        write_ports = []
        for cell_name, write in writes:
            require(all(int(write["parameters"][k], 2) == 1 for k in ("CLK_ENABLE", "CLK_POLARITY")),
                    "requires a positive-edge clocked write")
            wr = write["connections"]
            require(len(wr["CLK"]) == 1 and wr["CLK"][0] in
                    {p["bits"][0] for p in mapper.mod["ports"].values()
                     if p["direction"] == "input" and len(p["bits"]) == 1},
                    "write clock must be a direct scalar input")
            write_ports.extend(_write_chunks(name, cell_name, write, width))
            mapper.clock_bits.update(wr["CLK"])
        for _, port in reads + writes:
            require(len(port["connections"]["DATA"]) == width, "inconsistent data width")
        effective_sync_read = sync_read_mode_for(mapper, name)
        if (effective_sync_read == "dram"
                and not ({"tc_ram_type", "tc_pipeline_depth"} & set(attrs))):
            inferred_depth = infer_pipeline_depth(mapper, reads)
            # User selection chooses the memory type. When there is no
            # absorbable output-register chain (for example firtool's
            # registered-address read), keep the surrounding registers and
            # emit native DRAM with pipeline depth zero so cycle behavior is
            # unchanged.
            config = RamConfig(1, inferred_depth, config.little)
        outputs = pipeline_outputs(mapper, name, reads, config.latency)
        result.append((name, width, depth, outputs, write_ports, config))
    return result


def wire_memories(mapper, memories):
    graph = mapper.g
    pending = []
    origin_nodes = defaultdict(list)
    address_bases = {}
    # Allocate every read result before resolving addresses or write feedback.
    for name, width, depth, outputs, writes, config in memories:
        capacity = depth * (width // 8)
        count = max(1, capacity // BANK_BYTES)
        size = capacity // count
        reads = list(outputs)
        single = (len(reads) == len(writes) == 1 and config == RamConfig()
                  and writes[0].offset == 0 and writes[0].width == width)
        keys = [("read", cell) for cell in reads] + [("write", port) for port in writes]
        nodes = defaultdict(list)
        for bank in range(count):
            label = name if count == 1 else f"{name}[{bank}]"
            if single:
                owner = graph._add("sram", width, [], [size], label=label)
            else:
                # Ports use relative IDs, stable after pruning the entire group.
                settings = [size, len(reads), len(writes), *config.extra()]
                owner = graph._add("sram_bank", width, [], settings, label=label)
            for index, key in enumerate(keys, 1):
                reading = key[0] == "read"
                port = key[1]
                port_width = width if reading else port.width
                settings = [index, config.latency] if reading and config.latency else [index]
                node = owner if single else graph._add(
                    "sram_read" if reading else "sram_write", port_width, [], settings)
                nodes[key].append(node)
        for cell in outputs:
            ports = nodes[("read", cell)]
            selectors = []
            # Reserve muxes now so an address may depend on another read result.
            level = ports
            while len(level) > 1:
                level = [graph._add("mux_word", width, [-1, a, b])
                         for a, b in zip(level[::2], level[1::2])]
                selectors.append(level)
            mapper._register_output_bits(outputs[cell], level[0])
            mapper.cell_out_node[cell] = level[0]
            pending.append((ports, ("read", cell), name, width, depth,
                            mapper.cells[cell]["connections"], True, selectors, config.latency,
                            config, False, None))
        enable_overrides = _shared_write_enables(mapper, writes)
        for port, enable_override in zip(writes, enable_overrides, strict=True):
            ports = nodes[("write", port)]
            pending.append((ports, ("write", port), name, width, depth,
                            mapper.cells[port.cell]["connections"], False, [], config.latency,
                            config, not single, enable_override))

        for key, ports in nodes.items():
            cell = key[1] if key[0] == "read" else key[1].cell
            mapper.mapped_cells.add(cell)
            origin_nodes[cell].extend(ports)

    for cell, nodes in origin_nodes.items():
        mapper._record_origin(cell, tuple(nodes))

    for (ports, key, name, width, depth, pins, reading, selectors, latency,
         config, unwrap, enable_override) in pending:
        shift = (width // 8).bit_length() - 1
        address_bits = (depth - 1).bit_length()
        bits = pins["ADDR"]
        conditions = frozenset()
        if not reading:
            conditions = _enable_conditions(mapper, pins["EN"][key[1].offset])
        if unwrap:
            bits = _active_write_bits(mapper, bits, conditions)
        if any(b != "0" for b in bits[address_bits:]):
            raise ValueError(f"RAM {name}: address exceeds declared depth")
        port = None if reading else key[1]
        if port is None:
            byte_offset = 0
            enable = graph.const(1, 1)
        else:
            byte_offset = port.offset // 8
            if not config.little:
                byte_offset = width // 8 - byte_offset - port.width // 8
            enable = (enable_override if enable_override is not None else
                      mapper.resolve_bits([pins["EN"][port.offset]], 1))
        raw = _bits_for(byte_offset, shift) + bits[:address_bits]
        base_key = (name, tuple(bits[:address_bits]))
        base_address = address_bases.get(base_key)
        if base_address is None:
            base_raw = _bits_for(0, shift) + bits[:address_bits]
            base_address = mapper.resolve_bits(base_raw[:32], 32)
            address_bases[base_key] = base_address
        address = (base_address if not byte_offset else
                   graph.orw(base_address, graph.const(byte_offset, 32), 32))
        if len(ports) > 1:
            high_width = (len(ports) - 1).bit_length()
            high = mapper.resolve_bits(raw[32:] or ["0"], high_width)
            if reading:
                for _ in range(latency):
                    high = graph.register(high_width, enable, high)
                for bit, level in enumerate(selectors):
                    select = graph.slice(high, bit, 1)
                    for mux in level:
                        graph.nodes[mux]["inputs"][0] = select
        if not reading:
            data_bits = pins["DATA"]
            if unwrap:
                data_bits = _active_write_bits(mapper, data_bits, conditions)
            data = mapper.resolve_bits(data_bits[port.offset:port.offset + port.width],
                                       port.width)
        for index, node in enumerate(ports):
            we = enable
            if len(ports) > 1 and not reading:
                match = graph.eq(high, graph.const(index, high_width), high_width)
                we = graph.and1(enable, match)
            graph.nodes[node]["inputs"].extend((we, address))
            if not reading:
                graph.nodes[node]["inputs"].append(data)


def port_offsets(reads, writes):
    """Socket anchors relative to the memory body, in execution order."""
    y = -8 - 2 * reads - 3 * writes
    for count, height in ((reads, 2), (writes, 3)):
        for _ in range(count):
            yield y + 1
            y += height


def expand_ram(parts):
    """Emit native records, preserving one physical RAM per memory."""
    if not any(c["kind"] in ("sram", "sram_bank") for c in parts):
        return parts
    used = {c["permanent_id"] for c in parts}
    result = []
    for part in parts:
        if part["kind"] in ("sram_read", "sram_write"):
            kind = "load_port" if part["kind"] == "sram_read" else "store_port"
            result.append(dict(part, kind=kind, settings=[]))
            continue
        if part["kind"] not in ("sram", "sram_bank"):
            result.append(part)
            continue
        if part["rot"]:
            raise ValueError("Native RAM stacks require the upright orientation")
        x, y = part["pos"]
        config = RamConfig(*part["settings"][3:])
        result.append(dict(part, kind="ram", word_size=8, buffer_size=part["settings"][0],
                           is_little_endian=bool(config.little),
                           settings=[config.dram, config.latency, 0]))
        if part["kind"] == "sram_bank":
            continue
        ident = part["permanent_id"]
        for kind, offset in (("load_port", LOAD_Y), ("store_port", STORE_Y)):
            while ident in used or not ident:
                ident = (ident + 1) % (1 << 62)
            used.add(ident)
            result.append(dict(part, kind=kind, pos=(x, y+offset), permanent_id=ident,
                               settings=[], user_label=""))
    return result


def decode_ram(board, *, shapes=None):
    """Verify the native RAM contract before exposing its external pins to LVS."""
    parts = board["components"]
    if not any(c["kind"] in NATIVE for c in parts):
        return board
    from .tc_geometry import check_geometry
    check_geometry(parts, board["wires"], shapes=shapes)
    by_position = {c["pos"]: c for c in parts if c["kind"] in NATIVE}
    if len(by_position) != sum(c["kind"] in NATIVE for c in parts):
        raise ValueError("Overlapping RAM anchors")
    result = []
    for part in parts:
        if part["kind"] not in NATIVE:
            result.append(part)
            continue
        if part["kind"] != "ram":
            continue
        x, y = part["pos"]
        if by_position.pop((x, y), None) is None:
            raise ValueError("RAM anchor already used")
        # Walk upward from the socket. Stores occupy three rows, loads two.
        stack = []
        bottom = y - 9
        for kind, height in (("store_port", 3), ("load_port", 2)):
            while True:
                key = (x, bottom - height + 2)
                port = by_position.get(key)
                if not port or port["kind"] != kind:
                    break
                stack.append(by_position.pop(key))
                bottom -= height
        stack.reverse()
        reads = sum(c["kind"] == "load_port" for c in stack)
        writes = len(stack) - reads
        if not reads:
            raise ValueError("RAM load/store socket mismatch")
        capacity = part["buffer_size"]
        width = stack[0]["word_size"]
        settings = part["settings"]
        if (len(settings) != 3 or settings[0] not in (0, 1) or settings[2] != 0
                or not 0 <= settings[1] <= 31 or (not settings[0] and settings[1])):
            raise ValueError("Invalid native RAM mode or pipeline depth")
        config = RamConfig(settings[0], settings[1], int(part["is_little_endian"]))
        if (part["word_size"] != 8 or not 0 < capacity <= physical_bytes()
                or any(c["word_size"] not in WIDTHS or c["word_size"] // 8 > capacity
                       or c["settings"] for c in stack)
                or any(c["rot"] or c["init_data"] != "zeroes" for c in [part, *stack])):
            raise ValueError("Invalid native RAM configuration")
        # Endianness belongs to the RAM body. Store it in the IR configuration.
        body = dict(part, word_size=width, buffer_size=0, is_little_endian=True)
        if (reads == writes == 1 and config == RamConfig()
                and stack[1]["word_size"] == width):
            result.append(dict(body, kind="sram", settings=[capacity]))
        else:
            result.append(dict(body, kind="sram_bank",
                               settings=[capacity, reads, writes, *config.extra()]))
            for index, port in enumerate(stack, 1):
                kind = "sram_read" if index <= reads else "sram_write"
                settings = [index, config.latency] if index <= reads and config.latency else [index]
                result.append(dict(port, kind=kind, settings=settings))
    if by_position:
        raise ValueError("Detached RAM port")
    return dict(board, components=result)


def read_word(state, bank, address, width, little):
    data = bytes(state.get((bank, address + i), 0) for i in range(width // 8))
    return int.from_bytes(data, "little" if little else "big")


def write_word(state, bank, address, width, little, value):
    data = value.to_bytes(width // 8, "little" if little else "big")
    for i, byte in enumerate(data):
        state[bank, address + i] = byte
