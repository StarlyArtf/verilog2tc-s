"""Native v16 byte-addressed SRAM and DRAM. Ports stack above one shared memory body."""

import os
import warnings
from collections import Counter, defaultdict
from functools import lru_cache
from typing import NamedTuple

WIDTHS = (8, 16, 32, 64)
BANK_BYTES = 1 << 32  # Address pins carry 32-bit byte offsets.
# A load is two rows tall. A store is three. Ports execute top to bottom.
LOAD_Y, STORE_Y = -12, -10
NATIVE = {"ram", "load_port", "store_port", "pipelined_load_port"}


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
        config = RamConfig.parse(desc.get("attributes", {}), require)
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
        for _, write in writes:
            require(all(int(write["parameters"][k], 2) == 1 for k in ("CLK_ENABLE", "CLK_POLARITY")),
                    "requires a positive-edge clocked write")
            wr = write["connections"]
            require(len(wr["EN"]) == width and len(set(wr["EN"])) == 1,
                    "per-bit or byte write masks are unsupported")
            require(len(wr["CLK"]) == 1 and wr["CLK"][0] in
                    {p["bits"][0] for p in mapper.mod["ports"].values()
                     if p["direction"] == "input" and len(p["bits"]) == 1},
                    "write clock must be a direct scalar input")
            mapper.clock_bits.update(wr["CLK"])
        for _, port in reads + writes:
            require(len(port["connections"]["DATA"]) == width, "inconsistent data width")
        outputs = pipeline_outputs(mapper, name, reads, config.latency)
        result.append((name, width, depth, outputs, [w for w, _ in writes], config))
    return result


def wire_memories(mapper, memories):
    graph = mapper.g
    pending = []
    # Allocate every read result before resolving addresses or write feedback.
    for name, width, depth, outputs, writes, config in memories:
        capacity = depth * (width // 8)
        count = max(1, capacity // BANK_BYTES)
        size = capacity // count
        reads = list(outputs)
        single = len(reads) == len(writes) == 1 and config == RamConfig()
        nodes = defaultdict(list)
        for bank in range(count):
            label = name if count == 1 else f"{name}[{bank}]"
            if single:
                owner = graph._add("sram", width, [], [size], label=label)
            else:
                # Ports use relative IDs, stable after pruning the entire group.
                settings = [size, len(reads), len(writes), *config.extra()]
                owner = graph._add("sram_bank", width, [], settings, label=label)
            for index, cell in enumerate(reads + writes, 1):
                reading = cell in outputs
                settings = [index, config.latency] if reading and config.latency else [index]
                node = owner if single else graph._add(
                    "sram_read" if reading else "sram_write", width, [], settings)
                nodes[cell].append(node)
        for cell, ports in nodes.items():
            reading = cell in outputs
            selectors = []
            if reading:
                # Reserve muxes now so an address may depend on another read result.
                level = ports
                while len(level) > 1:
                    level = [graph._add("mux_word", width, [-1, a, b])
                             for a, b in zip(level[::2], level[1::2])]
                    selectors.append(level)
                mapper._register_output_bits(outputs[cell], level[0])
                mapper.cell_out_node[cell] = level[0]
            mapper.mapped_cells.add(cell)
            mapper._record_origin(cell, tuple(ports))
            pending.append((ports, name, width, depth, mapper.cells[cell]["connections"],
                            reading, selectors, config.latency))
    for ports, name, width, depth, pins, reading, selectors, latency in pending:
        shift = (width // 8).bit_length() - 1
        address_bits = (depth - 1).bit_length()
        bits = pins["ADDR"]
        if any(b != "0" for b in bits[address_bits:]):
            raise ValueError(f"RAM {name}: address exceeds declared depth")
        enable = graph.const(1, 1) if reading else mapper.resolve_bits(pins["EN"][:1], 1)
        raw = ["0"] * shift + bits[:address_bits]
        address = mapper.resolve_bits(raw[:32], 32)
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
            data = mapper.resolve_bits(pins["DATA"], width)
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
