"""
TC-IR: Unified Turing Complete Netlist Intermediate Representation
with full support for ALL native TC word/bit/sequential primitives,
constant folding, combinational node reuse, dead-node pruning, combinational
loop checking, and a cycle-accurate bit-exact simulator.
"""
from collections import defaultdict, deque
from functools import reduce
from operator import and_, or_, xor
from .tc_primitives import (
    TARGET, PIN_LAYOUT,
    BIT_OUTPUT_KINDS,
    DECODER_PIN,
    DECODER_PINS,
    SEQ_KINDS, STATE_PORTS, live_inputs,
    physical_width_limit,
)
from .tc_topology import strongly_connected
from .tc_ram import RamConfig, read_word, write_word


def _mask(bits: int) -> int:
    return (1 << bits) - 1


def _to_signed(val: int, bits: int) -> int:
    val &= _mask(bits)
    sign_bit = 1 << (bits - 1)
    return val - (1 << bits) if (val & sign_bit) else val


_BITWISE = {
    "and": (and_, False), "nand": (and_, True),
    "or": (or_, False), "nor": (or_, True),
    "xor": (xor, False), "xnor": (xor, True),
}
_COMMUTATIVE = {
    "add", "mul", "equal", "and_3_bit", "or_3_bit",
    *(f"{op}_{width}" for op in _BITWISE for width in ("bit", "word")),
}


class TCNetlist:
    """
    Graph of native Turing Complete v16 components.
    Each node dict:
      id: int
      kind: str (key in PIN_LAYOUT)
      bits: int (TC word_size; for equal/less_u/less_s, operand width while output is 1-bit)
      out_bits: int (actual output wire width)
      inputs: list[int] (source node IDs matching PIN_LAYOUT[kind][0])
      settings: list[int]
      label: str
      custom_string: str
    """

    def __init__(self, name: str = "Top", *, optimize: bool = False):
        # Hand-built graphs can specify a physical topology explicitly.
        self._optimize = optimize
        self.name = name
        self.nodes: list[dict] = []
        self.optimizer_report = {}
        self.broadcast_masks: set[int] = set()
        self.signal_bits: dict[int, tuple[tuple[str, int, int], ...]] = {}
        self.instance_paths: dict[int, tuple[str, ...]] = {}
        self.provenance: dict[int, dict] = {}
        self.net_hints: dict[int, dict[str, str]] = {}
        self.module_hints: dict[str, str] = {}
        self.wide_report = {
            "maximum_logical_width": 0,
            "maximum_physical_width": 0,
            "wide_value_count": 0,
            "materialized_segment_count": 0,
            "dynamic_word_select_count": 0,
            "dynamic_window_select_count": 0,
            "generated_mux_count": 0,
            "mux_tree_depth": 0,
            "removed_redundant_concat_count": 0,
            "unsupported_wide_operations": [],
            "operations": [],
        }
        self.mux_lowerings = {}
        self.port_bundles = {}
        self.chunk_lowerings = {}
        self.lowering_operations = {}
        self._const_cache: dict[tuple[int, int], int] = {}
        self._comb_cache: dict[tuple, int] = {}
        self._comb_reuses: set[int] | None = None

    def _add(
        self,
        kind: str,
        bits: int,
        inputs: list[int],
        settings: list[int] | None = None,
        label: str = "",
        custom_string: str = "",
        out_bits: int | None = None,
    ) -> int:
        nid = len(self.nodes)
        if out_bits is None:
            out_bits = 1 if kind in BIT_OUTPUT_KINDS else bits
        self.nodes.append({
            "id": nid,
            "kind": kind,
            "bits": bits,
            "out_bits": out_bits,
            "inputs": list(inputs),
            "settings": list(settings) if settings is not None else [],
            "label": label,
            "custom_string": custom_string,
        })
        return nid

    def out_width(self, nid: int) -> int:
        return self.nodes[nid]["out_bits"]

    def _const_value(self, nid: int) -> int | None:
        node = self.nodes[nid]
        if node["kind"] == "constant":
            return node["settings"][0] & _mask(node["bits"])
        if node["kind"] in ("on", "off"):
            return int(node["kind"] == "on")
        return None

    def _comb(
        self, kind: str, bits: int, inputs: list[int],
        settings: list[int] | None = None, custom_string: str = "",
        out_bits: int | None = None,
    ) -> int:
        """Build a pure node. Raw _add also serves circuit extraction and copying."""
        if not self._optimize and kind != "static_indexer":
            return self._add(kind, bits, inputs, settings, custom_string=custom_string, out_bits=out_bits)
        out_bits = bits if out_bits is None else out_bits
        if self._optimize and kind in _COMMUTATIVE:
            inputs = sorted(inputs)
        if self._optimize and all(0 <= src < len(self.nodes) for src in inputs):
            values = [self._const_value(src) for src in inputs]
            # Disabled switches have electrical semantics beyond the numeric evaluator.
            if not kind.startswith("switch_") and all(value is not None for value in values):
                n = {"kind": kind, "bits": bits, "inputs": inputs, "settings": settings}
                return self.const(self._evaluate(n, values), out_bits)

            replacement = self._identity(kind, bits, inputs, values)
            if replacement is not None and self.out_width(replacement) == out_bits:
                return replacement

        key = kind, bits, out_bits, tuple(inputs), tuple(settings or ()), custom_string
        if key in self._comb_cache:
            nid = self._comb_cache[key]
            if self._comb_reuses is not None:
                self._comb_reuses.add(nid)
            return nid
        nid = self._add(kind, bits, inputs, settings, custom_string=custom_string, out_bits=out_bits)
        self._comb_cache[key] = nid
        return nid

    def _identity(self, kind: str, bits: int, inputs: list[int], values: list[int | None]) -> int | None:
        a = inputs[0]
        if kind in ("neg", "not_bit", "not_word"):
            inner = self.nodes[a]
            if inner["kind"] == kind and inner["bits"] == bits:
                return inner["inputs"][0]
        if kind in ("and_3_bit", "or_3_bit"):
            if any(v is not None for v in values) or len(set(inputs)) < 3:
                return reduce(self.and1 if kind == "and_3_bit" else self.or1, inputs)
            return None
        if len(inputs) != 2:
            return None

        b = inputs[1]
        if a == b:
            if kind.startswith(("and_", "or_")):
                return a
            if kind.startswith(("nand_", "nor_")):
                if self.out_width(a) == bits:
                    return self.notw(a, bits)
            if kind == "equal":
                return self.const(1, 1)
            if kind in ("less_s", "less_u"):
                return self.const(0, 1)
            if kind.startswith(("xor_", "xnor_")):
                return self.const(_mask(bits) if kind.startswith("xnor_") else 0, bits)
        if kind in ("lsl", "lsr", "asr", "rol", "ror") and values[1] == 0:
            return a
        if kind not in _COMMUTATIVE:
            return None
        if values[1] is None:
            a, b = b, a
            value = values[0]
        else:
            value = values[1]
        if value is None:
            return None
        mask = _mask(bits)
        value &= mask
        if kind in ("add", "mul"):
            if kind == "mul" and value == 0:
                return self.const(0, bits)
            return a if value == (0 if kind == "add" else 1) else None

        op = kind.split("_", 1)[0]
        if op not in _BITWISE:
            return None
        if op in ("and", "nand") and value == 0:
            return self.const(mask if op == "nand" else 0, bits)
        if op in ("or", "nor") and value == mask:
            return self.const(0 if op == "nor" else mask, bits)
        if self.out_width(a) != bits:
            return None
        if (op in ("and", "nand") and value == mask) or (op in ("or", "nor") and value == 0):
            return self.notw(a, bits) if op in ("nand", "nor") else a
        if op in ("xor", "xnor") and value in (0, mask):
            return self.notw(a, bits) if (op == "xnor") != (value == mask) else a
        return None

    # ---------------- IO ----------------
    def cc_input(self, bits: int, label: str) -> int:
        return self._add("cc_input", bits, [], settings=[2], label=label, out_bits=bits)

    def cc_output(self, src: int, bits: int, label: str) -> int:
        return self._add("cc_output", bits, [src], settings=[0], label=label, out_bits=bits)

    # ---------------- Constants (TC min width = 2 for `constant`) ----------------
    def const(self, val: int, bits: int, label: str = "", dedup: bool = True) -> int:
        val &= _mask(bits)
        if dedup and not label and (val, bits) in self._const_cache:
            return self._const_cache[(val, bits)]
        if bits == 1:
            nid = self._add("on" if val else "off", 1, [], label=label)
        else:
            cs = hex(val) if (bits >= 16 and val >= 16) else str(val)
            nid = self._add("constant", bits, [], settings=[val], label=label, custom_string=cs)
        if dedup and not label:
            self._const_cache[(val, bits)] = nid
        return nid

    # ---------------- Slice / Concat ----------------
    def slice(self, x: int, start: int, width: int) -> int:
        if start == 0 and self.out_width(x) == width:
            return x
        return self._comb(
            "static_indexer", width, [x], settings=[start], custom_string=str(start),
        )

    def concat2(self, lo: int, hi: int) -> int:
        w = self.out_width(lo) + self.out_width(hi)
        assert TARGET.supports_concat(self.out_width(lo), self.out_width(hi)), (
            f"TC concat width {w} exceeds the target capability"
        )
        return self._comb("concatenator_2", w, [lo, hi], out_bits=w)

    def concat_many(self, parts_lsb_first: list[int]) -> int:
        """Balanced concatenator_2 tree (LSB first -> MSB last)."""
        assert parts_lsb_first
        cur = list(parts_lsb_first)
        while len(cur) > 1:
            nxt = []
            for i in range(0, len(cur), 2):
                if i + 1 < len(cur):
                    nxt.append(self.concat2(cur[i], cur[i + 1]))
                else:
                    nxt.append(cur[i])
            cur = nxt
        return cur[0]

    # ---------------- Storage & Control ----------------
    def register(self, bits: int, we: int | None = None, data: int | None = None, label: str = "") -> int:
        kind = "register_bit" if bits == 1 else "register_word"
        ins = [we if we is not None else -1, data if data is not None else -1]
        return self._add(kind, bits, ins, label=label, out_bits=bits)

    def wire_register(self, rid: int, we: int, data: int):
        self.nodes[rid]["inputs"] = [we, data]

    def counter(self, bits: int, overwrite_en: int | None = None, overwrite_val: int | None = None, label: str = "") -> int:
        assert bits >= 2, "TC counter requires bits >= 2"
        ins = [overwrite_en if overwrite_en is not None else -1, overwrite_val if overwrite_val is not None else -1]
        return self._add("counter", bits, ins, label=label, out_bits=bits)

    def wire_counter(self, cid: int, overwrite_en: int, overwrite_val: int):
        self.nodes[cid]["inputs"] = [overwrite_en, overwrite_val]

    def mux(self, sel: int, in0: int, in1: int, bits: int | None = None) -> int:
        if bits is None:
            bits = max(self.out_width(in0), self.out_width(in1))
        if not self._optimize:
            if bits == 1:
                return self.or1(self.and1(self.not1(sel), in0), self.and1(sel, in1))
            return self._comb("mux_word", bits, [sel, in0, in1])
        selected = self._const_value(sel)
        if selected is not None or in0 == in1:
            arm = in1 if selected is not None and selected & 1 else in0
            if self.out_width(arm) == bits:
                return arm
        if bits == 1:
            # The game drops mux_bit when loading a custom component.
            zero_arm = self._const_value(in0)
            one_arm = self._const_value(in1)
            if zero_arm is not None and one_arm is not None and self.out_width(sel) == 1:
                if (zero_arm ^ one_arm) & 1:
                    return self.not1(sel) if zero_arm & 1 else sel
                return self.const(zero_arm, 1)
            if zero_arm is not None and zero_arm & 1:
                return self.or1(self.not1(sel), in1)
            if one_arm is not None and one_arm & 1:
                return self.or1(sel, in0)
            return self.or1(self.and1(self.not1(sel), in0), self.and1(sel, in1))
        return self._comb("mux_word", bits, [sel, in0, in1], out_bits=bits)

    def switch(self, en: int, data: int, bits: int | None = None, *, repeated_bit=False) -> int:
        if bits is None:
            bits = self.out_width(data)
        kind = "switch_bit" if bits == 1 else "switch_word"
        # A synthetic bit broadcast can be used as a numeric mask. Never
        # tag a switch that was also requested for electrical use via CSE.
        start = len(self.nodes)
        result = self._comb(kind, bits, [en, data], out_bits=bits)
        if repeated_bit and result == start:
            self.broadcast_masks.add(result)
        elif not repeated_bit:
            self.broadcast_masks.discard(result)
        return result

    # ---------------- Arithmetic & Compare ----------------
    def add(self, a: int, b: int, bits: int) -> int:
        if bits == 1:
            return self.xor1(a, b)
        return self._comb("add", bits, [a, b], out_bits=bits)

    def inc(self, a: int, bits: int) -> int:
        if bits == 1:
            return self.not1(a)
        return self._comb("inc", bits, [a], out_bits=bits)

    def neg(self, a: int, bits: int) -> int:
        if bits == 1:
            return a
        return self._comb("neg", bits, [a], out_bits=bits)

    def sub(self, a: int, b: int, bits: int) -> int:
        if bits == 1:
            return self.xor1(a, b)
        return self.add(a, self.neg(b, bits), bits)

    def mul(self, a: int, b: int, bits: int) -> int:
        if bits == 1:
            return self.and1(a, b)
        return self._comb("mul", bits, [a, b], out_bits=bits)

    def div(self, a: int, b: int, bits: int) -> int:
        return self._comb("div", bits, [a, b], out_bits=bits)

    def mod(self, a: int, b: int, bits: int) -> int:
        return self._comb("mod", bits, [a, b], out_bits=bits)

    def eq(self, a: int, b: int, bits: int) -> int:
        if bits == 1:
            return self.xnor1(a, b)
        return self._comb("equal", bits, [a, b], out_bits=1)

    def ltu(self, a: int, b: int, bits: int) -> int:
        if bits == 1:
            return self.and1(self.not1(a), b)
        return self._comb("less_u", bits, [a, b], out_bits=1)

    def lts(self, a: int, b: int, bits: int) -> int:
        if bits == 1:
            # 1-bit signed: 1 is -1, 0 is 0 -> a < b iff a==1 and b==0
            return self.and1(a, self.not1(b))
        return self._comb("less_s", bits, [a, b], out_bits=1)

    # ---------------- Bit-count & Shift / Rotate ----------------
    def clz(self, a: int, bits: int) -> int:
        return self._comb("clz", bits, [a], out_bits=bits)

    def ctz(self, a: int, bits: int) -> int:
        return self._comb("ctz", bits, [a], out_bits=bits)

    def lsl(self, a: int, sh: int, bits: int) -> int:
        return self._comb("lsl", bits, [a, sh], out_bits=bits)

    def lsr(self, a: int, sh: int, bits: int) -> int:
        return self._comb("lsr", bits, [a, sh], out_bits=bits)

    def asr(self, a: int, sh: int, bits: int) -> int:
        return self._comb("asr", bits, [a, sh], out_bits=bits)

    def _rotate(self, a, sh, bits, *, left):
        """Lower explicit rotate helpers without emitting the game's ROL/ROR."""
        if bits == 1:
            return a
        sw = self.out_width(sh)
        if bits & (bits - 1) == 0:
            width = bits.bit_length() - 1
            if sw > width:
                sh = self.slice(sh, 0, width)
            elif sw < width:
                sh = self.concat2(sh, self.const(0, width - sw))
            # For s=0 both shifts yield a, and a | a == a.
            back = self.neg(sh, width)
        else:
            width = max(sw, bits.bit_length())
            modulus = self.const(bits, width)
            if sw < width:
                sh = self.concat2(sh, self.const(0, width - sw))
            else:
                sh = self.mod(sh, modulus, width)
            back = self.sub(modulus, sh, width)
        l, r = (sh, back) if left else (back, sh)
        return self.orw(self.lsl(a, l, bits), self.lsr(a, r, bits), bits)

    def rol(self, a: int, sh: int, bits: int) -> int:
        return self._rotate(a, sh, bits, left=True)

    def ror(self, a: int, sh: int, bits: int) -> int:
        return self._rotate(a, sh, bits, left=False)

    # ---------------- Bitwise (Word & Bit) ----------------
    def andw(self, a: int, b: int, bits: int) -> int:
        return self.and1(a, b) if bits == 1 else self._comb("and_word", bits, [a, b], out_bits=bits)

    def orw(self, a: int, b: int, bits: int) -> int:
        return self.or1(a, b) if bits == 1 else self._comb("or_word", bits, [a, b], out_bits=bits)

    def xorw(self, a: int, b: int, bits: int) -> int:
        return self.xor1(a, b) if bits == 1 else self._comb("xor_word", bits, [a, b], out_bits=bits)

    def notw(self, a: int, bits: int) -> int:
        return self.not1(a) if bits == 1 else self._comb("not_word", bits, [a], out_bits=bits)

    def nandw(self, a: int, b: int, bits: int) -> int:
        return self.nand1(a, b) if bits == 1 else self._comb("nand_word", bits, [a, b], out_bits=bits)

    def norw(self, a: int, b: int, bits: int) -> int:
        return self.nor1(a, b) if bits == 1 else self._comb("nor_word", bits, [a, b], out_bits=bits)

    def xnorw(self, a: int, b: int, bits: int) -> int:
        return self.xnor1(a, b) if bits == 1 else self._comb("xnor_word", bits, [a, b], out_bits=bits)

    def and1(self, a: int, b: int) -> int: return self._comb("and_bit", 1, [a, b], out_bits=1)
    def or1(self, a: int, b: int) -> int: return self._comb("or_bit", 1, [a, b], out_bits=1)
    def xor1(self, a: int, b: int) -> int: return self._comb("xor_bit", 1, [a, b], out_bits=1)
    def not1(self, a: int) -> int: return self._comb("not_bit", 1, [a], out_bits=1)
    def nand1(self, a: int, b: int) -> int: return self._comb("nand_bit", 1, [a, b], out_bits=1)
    def nor1(self, a: int, b: int) -> int: return self._comb("nor_bit", 1, [a, b], out_bits=1)
    def xnor1(self, a: int, b: int) -> int: return self._comb("xnor_bit", 1, [a, b], out_bits=1)
    def and3(self, a: int, b: int, c: int) -> int: return self._comb("and_3_bit", 1, [a, b, c], out_bits=1)
    def or3(self, a: int, b: int, c: int) -> int: return self._comb("or_3_bit", 1, [a, b, c], out_bits=1)

    def decoder(self, source: int, disable: int | None = None) -> tuple[int, ...]:
        """Return one logical wire ID per physical decoder output."""
        width = self.out_width(source)
        kind = f"decoder_{width}"
        if kind not in DECODER_PINS or (width != 3 and disable is not None):
            raise ValueError(f"Unsupported decoder input width or disable pin: {width}")
        inputs = [source]
        if width == 3:
            inputs.append(self.const(0, 1) if disable is None else disable)
        owner = self._add(kind, width, inputs, out_bits=1 << width)
        return self._decoder_pins(owner)

    def _decoder_pins(self, owner: int) -> tuple[int, ...]:
        offsets = DECODER_PINS[self.nodes[owner]["kind"]]
        return tuple(self._add(DECODER_PIN, 1, [owner], [index])
                     for index in range(len(offsets)))

    # ---------------- Graph Optimization & Checks ----------------
    def prune_unused(self, *, placement_order=None, replacements=None) -> "TCNetlist":
        """Remove all nodes that cannot reach any cc_output (and preserve all cc_input)."""
        replacements = replacements or {}
        reachable = set()
        stack = [n["id"] for n in self.nodes if n["kind"] in ("cc_output", "cc_input")]
        while stack:
            nid = stack.pop()
            nid = replacements.get(nid, nid)
            if nid in reachable:
                continue
            reachable.add(nid)
            node = self.nodes[nid]
            if node["kind"] == "sram_read":
                stack.append(nid - node["settings"][0])
            elif node["kind"] == "sram_bank":
                _, reads, writes = node["settings"][:3]
                stack.extend(range(nid + 1, nid + 1 + reads + writes))
            for src in self.nodes[nid]["inputs"]:
                if src >= 0 and src not in reachable:
                    stack.append(src)

        # Physical decoder pins still exist when a consumer uses only some of them.
        reachable.update(n["id"] for n in self.nodes
                         if n["kind"] == DECODER_PIN and n["inputs"][0] in reachable)
        old_to_new = {}
        new_g = TCNetlist(name=self.name, optimize=self._optimize)
        # Preserve source order for equal-cost layout tie breaks after rewrites.
        ordered = self.nodes
        if placement_order:
            ordered = sorted(ordered, key=lambda n: placement_order.get(n["id"], n["id"]))
        new_g.optimizer_report = self.optimizer_report.copy()
        for n in ordered:
            if n["id"] in reachable:
                new_id = len(new_g.nodes)
                old_to_new[n["id"]] = new_id
                nn = dict(n)
                nn["id"] = new_id
                nn["inputs"] = list(n["inputs"])
                nn["settings"] = list(n["settings"])
                new_g.nodes.append(nn)
        # Redirect references, including lowering metadata, to inferred load ports.
        for old, new in replacements.items():
            if new in old_to_new:
                old_to_new[old] = old_to_new[new]
        for nn in new_g.nodes:
            nn["inputs"] = [old_to_new[s] for s in nn["inputs"]]
        new_g.broadcast_masks = {old_to_new[i] for i in self.broadcast_masks if i in old_to_new}
        new_g.signal_bits = {old_to_new[n]: bits for n, bits in self.signal_bits.items() if n in old_to_new}
        new_g.instance_paths = {old_to_new[n]: path for n, path in self.instance_paths.items() if n in old_to_new}
        new_g.provenance = {old_to_new[n]: info for n, info in self.provenance.items() if n in old_to_new}
        new_g.mux_lowerings = {cell: tree.remap(old_to_new)
                               for cell, tree in self.mux_lowerings.items()}
        new_g.port_bundles = self.port_bundles.copy()
        new_g.chunk_lowerings = {key: group.remap(old_to_new)
                                 for key, group in self.chunk_lowerings.items()}
        new_g.lowering_operations = {cell: op.remap(old_to_new)
                                     for cell, op in self.lowering_operations.items()}
        new_g.net_hints = {old_to_new[n]: hints for n, hints in self.net_hints.items() if n in old_to_new}
        new_g.module_hints = self.module_hints.copy()
        new_g.wide_report = {
            **self.wide_report,
            "unsupported_wide_operations": list(
                self.wide_report.get("unsupported_wide_operations", [])
            ),
            "operations": list(self.wide_report.get("operations", [])),
        }
        new_g._const_cache = {key: old_to_new[n] for key, n in self._const_cache.items() if n in old_to_new}
        for key, node in self._comb_cache.items():
            if node in old_to_new and node not in replacements:
                kind, bits, out_bits, inputs, settings, custom_string = key
                new_key = kind, bits, out_bits, tuple(old_to_new[src] for src in inputs), settings, custom_string
                new_g._comb_cache[new_key] = old_to_new[node]
        return new_g

    def validate_physical_widths(self) -> dict[str, int]:
        """Reject compiler-wide values that escaped legalization."""
        maximum = 0
        for node in self.nodes:
            kind = node["kind"]
            if kind == DECODER_PIN:
                widths = (node["bits"], node["out_bits"])
            elif kind in DECODER_PINS:
                expected = physical_width_limit(kind)
                if node["bits"] != expected:
                    raise ValueError(
                        f"Physical width violation: {kind}#{node['id']} input width "
                        f"{node['bits']} != {expected}"
                    )
                if node["out_bits"] != len(DECODER_PINS[kind]):
                    raise ValueError(
                        f"Physical width violation: {kind}#{node['id']} has "
                        f"{node['out_bits']} logical outputs, expected "
                        f"{len(DECODER_PINS[kind])}"
                    )
                widths = (node["bits"],)
            else:
                limit = physical_width_limit(kind)
                widths = (node["bits"], node["out_bits"])
                if any(width < 1 or width > limit for width in widths):
                    raise ValueError(
                        f"Physical width violation: {kind}#{node['id']} widths "
                        f"{widths} exceed component limit {limit}"
                    )
            if kind != DECODER_PIN and len(node["inputs"]) != len(PIN_LAYOUT[kind][0]):
                raise ValueError(f"Physical width violation: incorrect pin count for {kind}#{node['id']}")
            maximum = max(maximum, *widths)
            for pin, source in enumerate(node["inputs"]):
                if not 0 <= source < len(self.nodes):
                    raise ValueError(f"Invalid physical connection to {kind}#{node['id']}: {source}")
                width = self.out_width(source)
                maximum = max(maximum, width)
                if kind != DECODER_PIN and not TARGET.supports_port_width(
                    kind, pin, width, word_width=node["bits"],
                ):
                    raise ValueError(
                        f"Physical width violation: {kind}#{node['id']} input {pin} has width {width}"
                    )
            if kind == "concatenator_2":
                expected = sum(self.out_width(source) for source in node["inputs"])
                if expected != node["out_bits"]:
                    raise ValueError(
                        f"Physical width violation: concatenator_2#{node['id']} "
                        f"inputs total {expected}, output is {node['out_bits']}"
                    )
            if kind == "static_indexer":
                source_width = self.out_width(node["inputs"][0])
                start = node["settings"][0]
                if not TARGET.supports_slice(source_width, start, node["out_bits"]):
                    raise ValueError(
                        f"Physical width violation: static_indexer#{node['id']} "
                        f"slice [{start + node['out_bits'] - 1}:{start}] exceeds "
                        f"source width {source_width}"
                    )
        if any(self.out_width(node["id"]) > physical_width_limit(node["kind"])
               for node in self.nodes if node["kind"] not in DECODER_PINS
               and node["kind"] != DECODER_PIN):
            raise ValueError("Physical width validation failed")
        self.wide_report["maximum_physical_width"] = maximum
        return self.wide_report

    def topo_order(self) -> list[int]:
        """
        Return topological evaluation order for combinational nodes.
        Sequential nodes (register_word, register_bit, counter) act as loop-breakers
        and are placed first (their outputs come from previous cycle state).
        Raises ValueError if a combinational cycle exists!
        """
        n = len(self.nodes)
        indeg = [0] * n
        adj = defaultdict(list)
        for node in self.nodes:
            nid = node["id"]
            if any(not 0 <= src < n for src in node["inputs"]):
                raise ValueError(f"Invalid or undriven input on {node['kind']}#{nid}")
            for src in live_inputs(node):
                adj[src].append(nid)
                indeg[nid] += 1

        q = deque([i for i in range(n) if indeg[i] == 0])
        order = []
        while q:
            u = q.popleft()
            order.append(u)
            for v in adj[u]:
                indeg[v] -= 1
                if indeg[v] == 0:
                    q.append(v)

        if len(order) != n:
            cycles = strongly_connected([adj[i] for i in range(n)])
            detail = [[f"{self.nodes[i]['kind']}#{i}" for i in cycle[:12]] for cycle in cycles[:5]]
            raise ValueError(f"Combinational loop detected in SCCs: {detail}")
        return order

    def _evaluate(self, n: dict, ins: list[int]) -> int:
        k = n["kind"]
        bits = n["bits"]
        mask = _mask(bits)
        if k == "constant":
            v = n["settings"][0] & mask
        elif k == "off":
            v = 0
        elif k == "on":
            v = 1
        elif k in DECODER_PINS:
            v = 0 if k == "decoder_3" and (ins[1] & 1) else 1 << (ins[0] & mask)
        elif k == DECODER_PIN:
            v = (ins[0] >> n["settings"][0]) & 1
        elif k == "static_indexer":
            v = (ins[0] >> n["settings"][0]) & mask
        elif k == "concatenator_2":
            lo_w = self.out_width(n["inputs"][0])
            v = (ins[0] | (ins[1] << lo_w)) & mask
        elif k in ("mux_word", "mux_bit"):
            v = (ins[2] if (ins[0] & 1) else ins[1]) & mask
        elif k in ("switch_word", "switch_bit"):
            v = (ins[1] & mask) if (ins[0] & 1) else 0
        elif k == "add":
            v = (ins[0] + ins[1]) & mask
        elif k == "inc":
            v = (ins[0] + 1) & mask
        elif k == "neg":
            v = (-ins[0]) & mask
        elif k == "mul":
            v = (ins[0] * ins[1]) & mask
        elif k == "div":
            a, b = ins[0] & mask, ins[1] & mask
            v = (a // b) & mask if b != 0 else mask
        elif k == "mod":
            a, b = ins[0] & mask, ins[1] & mask
            v = (a % b) & mask if b != 0 else a
        elif k == "equal":
            v = 1 if ((ins[0] & mask) == (ins[1] & mask)) else 0
        elif k == "less_u":
            v = 1 if ((ins[0] & mask) < (ins[1] & mask)) else 0
        elif k == "less_s":
            v = 1 if (_to_signed(ins[0], bits) < _to_signed(ins[1], bits)) else 0
        elif k == "clz":
            x = ins[0] & mask
            v = bits if x == 0 else (bits - x.bit_length())
        elif k == "ctz":
            x = ins[0] & mask
            if x == 0:
                v = bits
            else:
                v = (x & -x).bit_length() - 1
        elif k == "lsl":
            sh = ins[1]
            v = ((ins[0] << sh) & mask) if sh < bits else 0
        elif k == "lsr":
            sh = ins[1]
            v = ((ins[0] & mask) >> sh) if sh < bits else 0
        elif k == "asr":
            sh = ins[1]
            sa = _to_signed(ins[0], bits)
            v = (sa >> min(sh, bits - 1)) & mask
        elif k == "rol":
            sh = ins[1] % bits
            x = ins[0] & mask
            v = ((x << sh) | (x >> (bits - sh))) & mask if sh else x
        elif k == "ror":
            sh = ins[1] % bits
            x = ins[0] & mask
            v = ((x >> sh) | (x << (bits - sh))) & mask if sh else x
        elif k in ("not_word", "not_bit"):
            v = (~ins[0]) & mask
        elif (op := k.split("_", 1)[0]) in _BITWISE:
            operation, invert = _BITWISE[op]
            value = reduce(operation, ins)
            v = (~value if invert else value) & mask
        elif k == "cc_output":
            v = ins[0] & mask
        else:
            raise ValueError(f"Unsupported TC primitive in simulator: {k}")
        return v

    # ---------------- Cycle-Accurate Bit-Exact Simulator ----------------
    def step(
        self,
        input_vals: dict[str, int] | None = None,
        state: dict[int | tuple[int, int], int] | None = None,
        topo: list[int] | None = None,
    ) -> tuple[dict[str, int], dict[int | tuple[int, int], int], list[int]]:
        """
        Evaluate 1 clock cycle:
          1. Sequential nodes output their current `state[nid]` (default 0).
          2. Combinational nodes evaluate in topological order.
          3. Sequential nodes compute `next_state[nid]` from their current-cycle inputs.
        Returns (output_dict_by_label, next_state, all_node_vals).
        """
        input_vals = input_vals or {}
        state = state or {}
        if topo is None:
            topo = self.topo_order()

        vals = [0] * len(self.nodes)
        for nid in topo:
            n = self.nodes[nid]
            k = n["kind"]
            bits = n["bits"]
            mask = _mask(bits)
            if k == "cc_input":
                v = input_vals.get(n["label"], 0) & mask
            elif k in ("sram_bank", "sram_write"):
                v = 0  # No physical output.
            elif k == "sram":
                enable, address = live_inputs(n)
                v = state.get((nid, vals[address]), 0) & mask if vals[enable] else 0
            elif k == "sram_read":
                bank = nid - n["settings"][0]
                config = RamConfig(*self.nodes[bank]["settings"][3:])
                enable, address = n["inputs"]
                if config.latency:
                    v = state.get(nid, (0,))[0]
                else:
                    v = read_word(state, bank, vals[address], bits, config.little) if vals[enable] else 0
            elif k in SEQ_KINDS:
                v = state.get(nid, 0) & mask
            else:
                ins = [vals[i] for i in n["inputs"]]
                v = self._evaluate(n, ins)
            vals[nid] = v

        # Compute next state for sequential elements
        next_state = dict(state)
        for n in self.nodes:
            nid = n["id"]
            k = n["kind"]
            if k == "sram":
                enable, address, data = n["inputs"][STATE_PORTS[k].write_start:]
                if vals[enable]:
                    next_state[nid, vals[address]] = vals[data] & _mask(n["bits"])
                continue
            if k in ("sram_read", "sram_write"):
                bank = nid - n["settings"][0]
                config = RamConfig(*self.nodes[bank]["settings"][3:])
                enable, address = n["inputs"][:2]
                if k == "sram_write" and vals[enable]:
                    write_word(next_state, bank, vals[address], n["bits"], config.little,
                               vals[n["inputs"][2]] & _mask(n["bits"]))
                elif k == "sram_read" and config.latency:
                    # Sample the old bytes after all address logic has settled.
                    value = read_word(state, bank, vals[address], n["bits"], config.little)
                    queue = state.get(nid, (0,) * config.latency)
                    next_state[nid] = queue[1:] + (value if vals[enable] else 0,)
                continue
            if k not in SEQ_KINDS:
                continue
            mask = _mask(n["bits"])
            in0 = vals[n["inputs"][0]] & 1
            in1 = vals[n["inputs"][1]] & mask
            cur = state.get(nid, 0) & mask
            if k in ("register_word", "register_bit"):
                next_state[nid] = in1 if in0 else cur
            elif k == "counter":
                # TC counter: overwrite_en==1 -> load overwrite_val, else cur + 1
                next_state[nid] = in1 if in0 else ((cur + 1) & mask)

        outputs = {
            n["label"]: vals[n["id"]]
            for n in self.nodes
            if n["kind"] == "cc_output"
        }
        return outputs, next_state, vals


    def step_logical(self, inputs, state=None, topo=None):
        """Simulate using the original HDL port names and logical integer values."""
        if not self.port_bundles:
            return self.step(inputs, state, topo)
        physical = {}
        for name, bundle in self.port_bundles.items():
            if bundle.direction == "input":
                physical.update(bundle.split(inputs.get(name, 0)))
        outputs, state, node_values = self.step(physical, state, topo)
        return {
            name: bundle.join(outputs) for name, bundle in self.port_bundles.items()
            if bundle.direction == "output"
        }, state, node_values
