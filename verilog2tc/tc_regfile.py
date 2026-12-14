"""Infer zero-initialized game SRAM from complete decoded register files."""
import warnings
from collections import defaultdict
from dataclasses import replace
from typing import NamedTuple

from .tc_control import comparison
from .tc_ram import BANK_BYTES, WIDTHS, physical_bytes


class Bank(NamedTuple):
    width: int
    address: int
    enable: int | None
    data: int
    reset: int | None


def _write(g, node):
    """Recognize the common D/WE form emitted for DFFE and synchronous SDFFE."""
    enable, data = node["inputs"]
    reset = None
    we, d = g.nodes[enable], g.nodes[data]
    if we["kind"] == "or_bit" and d["kind"] == "mux_word":
        sel, payload, clear = d["inputs"]
        if sel in we["inputs"] and g._const_value(clear) == 0:
            reset, data = sel, payload
            enable = we["inputs"][1 - we["inputs"].index(sel)]
    we = g.nodes[enable]
    if we["kind"] == "and_bit":
        a, b = we["inputs"]
        candidates = [(a, b), (b, a)]
    else:
        candidates = [(enable, None)]
    for hit, common in candidates:
        match = comparison(g, hit)
        if match:
            address, slot = match
            yield Bank(node["bits"], address, common, data, reset), slot


def _read_trees(g, regs, depth, width, users):
    """Walk up from each pair, requiring the same select across a whole level."""
    zero = 0 not in regs
    bottom = {reg: slot for slot, reg in regs.items()}
    level = {reg: (slot, (), frozenset()) for reg, slot in bottom.items()}
    span = 1
    while span < depth and level:
        parents = {dst for child in level for dst in users[child]}
        next_level = {}
        for dst in sorted(parents):
            node = g.nodes[dst]
            if node["kind"] != "mux_word" or node["bits"] != width:
                continue
            sel, a, b = node["inputs"]
            if b not in level or g.out_width(sel) != 1:
                continue
            right, keys, right_nodes = level[b]
            left = level.get(a)
            if zero and span == 1 and right == 1 and g._const_value(a) == 0:
                left = (0, (), frozenset())
            if left is None or left[0] % (2*span) or left[0]+span != right or left[1] != keys:
                continue
            next_level[dst] = (left[0], keys + (sel,), left[2] | right_nodes | {dst})
        level = next_level
        span *= 2
    if not level:
        return {}
    internal = set().union(*(entry[2] for entry in level.values())) - level.keys()
    # No consumer may observe an individual register or an intermediate tap.
    allowed = internal | level.keys()
    if any(users[x] - allowed for x in internal | bottom.keys()):
        return {}
    return {root: entry[1] for root, entry in level.items()}


def _byte_address(g, addr, width):
    shift = (width // 8).bit_length() - 1
    high = 32 - shift - g.out_width(addr)
    parts = [g.const(0, shift)] if shift else []
    parts.append(addr)
    if high:
        parts.append(g.const(0, high))
    return g.concat_many(parts)


def _read_address(g, keys):
    # Most generated trees use consecutive slices of one instruction or address.
    nodes = [g.nodes[i] for i in keys]
    if all(n["kind"] == "static_indexer" and n["inputs"] == nodes[0]["inputs"]
           and n["settings"][0] == nodes[0]["settings"][0] + j for j, n in enumerate(nodes)):
        return g.slice(nodes[0]["inputs"][0], nodes[0]["settings"][0], len(keys))
    return g.concat_many(list(keys))


def infer_register_files(g):
    users = defaultdict(set)
    groups = defaultdict(dict)
    for n in g.nodes:
        for x in n["inputs"]:
            users[x].add(n["id"])
        if n["kind"] == "register_word" and n["bits"] in WIDTHS:
            for bank, slot in _write(g, n):
                slots = groups[bank]
                slots[slot] = None if slot in slots else n["id"]

    reports, replacements, claimed, order = [], {}, set(), {}
    for bank, slots in groups.items():
        depth = 1 << g.out_width(bank.address)
        width = bank.width
        size = depth * (width // 8)
        # Only full arrays and an optional hardwired zero at index 0.
        if (depth < 4 or len(slots) + int(0 not in slots) != depth
                or None in slots.values() or claimed.intersection(slots.values())
                or size > BANK_BYTES or size > physical_bytes()):
            continue
        reads = _read_trees(g, slots, depth, width, users)
        if not reads:
            continue
        claimed.update(slots.values())
        en = bank.enable if bank.enable is not None else g.const(1, 1)
        if bank.reset is not None:
            en = g.and1(en, g.not1(bank.reset))
        if 0 not in slots:
            zero = g.const(0, g.out_width(bank.address))
            en = g.and1(en, g.not1(g.eq(bank.address, zero, g.out_width(bank.address))))
        write_addr = _byte_address(g, bank.address, width)
        addresses = [_byte_address(g, _read_address(g, keys), width) for keys in reads.values()]
        on = g.const(1, 1)
        # Keep the bank and its relative-index ports contiguous, loads before store.
        start = len(g.nodes)
        label = f"regfile_{len(reports)}"
        if len(reads) == 1:
            # A 1R1W SRAM is one logical node in the v16 reader.
            replacements[next(iter(reads))] = g._add(
                "sram", width, [on, addresses[0], en, write_addr, bank.data], [size], label=label)
        else:
            g._add("sram_bank", width, [], [size, len(reads), 1], label=label)
            for j, (root, address) in enumerate(zip(reads, addresses), 1):
                replacements[root] = g._add("sram_read", width, [on, address], [j])
            g._add("sram_write", width, [en, write_addr, bank.data], [len(reads)+1])
        order.update(dict.fromkeys(range(start, len(g.nodes)), min(slots.values())))
        reports.append(dict(width=width, depth=depth, bytes=size, reads=len(reads), writes=1,
                            zero_register=0 not in slots, reset_clear_removed=bank.reset is not None))
        if bank.reset is not None:
            warnings.warn(f"{g.name}: inferred {depth}x{width} game SRAM register file. "
                          "Runtime reset blocks writes but retains register contents. "
                          "Only game initialization clears this storage.", stacklevel=3)
    if replacements:
        # Preserve logical output spans without assigning MUX geometry to a load.
        for key, tree in g.mux_lowerings.items():
            if any(step.component in replacements for step in tree.steps):
                steps = tuple(replace(step, component=None, disposition="simplified")
                              if step.component in replacements else step for step in tree.steps)
                g.mux_lowerings[key] = replace(tree, steps=steps)
        g = g.prune_unused(replacements=replacements, placement_order=order)
    return g, reports
