"""
Middle-end Legalizer & Tech-Mapper: Yosys Word-Level JSON -> TC-IR (TCNetlist).

Maps Verilog constructs onto ALL native Turing Complete primitives:
  - Storage/Control: register_word, register_bit, counter, constant, mux_word, switch_word, switch_bit
  - Arithmetic/Compare: add, mul, div, mod, less_s, less_u, equal, inc, neg
  - Bitcount/Shift: clz, ctz, asr, lsr, lsl (rotates use shifts and OR)
  - Bitwise (Word & Bit): and, or, not, nand, nor, xnor, xor
  - Peephole Fusions:
      * $add(x, 1) / $add(1, x)            -> inc
      * $sub(a, b)                         -> add(a, neg(b))
      * $not($and(a, b))                   -> nand_word / nand_bit
      * $not($or(a, b))                    -> nor_word / nor_bit
      * $not($xor(a, b))                   -> xnor_word / xnor_bit
      * $dff/$sdff with D = q + 1          -> counter
"""
from collections import defaultdict
from contextlib import contextmanager
import math
from .tc_provenance import ChunkLowering, ChunkStep, MuxLowering, MuxStep, OperationLowering
from .tc_ir import TCNetlist
from .field_decode import FieldPlanner, control_enable_lookup
from .tc_optimizer import TCOptimizer
from .tc_primitives import TARGET
from .tc_wide import (
    PhysicalBundle, PhysicalChunk, PortBundle,
    PHYSICAL_WORD_WIDTH,
    SignalSegment,
    WideValue,
    materialize_chunks,
    materialize_range,
)


def _param_int(params: dict, key: str, default: int = 0) -> int:
    v = params.get(key, default)
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        return int(v, 2) if set(v) <= {"0", "1"} and len(v) > 0 else int(v, 0)
    return default


def _is_const_bits(bits: list) -> tuple[bool, int]:
    """Check if a Yosys bit-vector is purely constant 0/1/x and return (True, value)."""
    val = 0
    for i, b in enumerate(bits):
        if isinstance(b, int):
            return False, 0
        if b == "1":
            val |= (1 << i)
        elif b in ("0", "x", "z"):
            pass
        else:
            return False, 0
    return True, val


class YosysToTCMapper:
    def __init__(self, module_name: str, mod_def: dict, *, opt_level=2, field_decode=False,
                 sync_read_overrides=None):
        from .tc_ram import SYNC_READ_MODES
        overrides = {}
        for name, mode in (sync_read_overrides or {}).items():
            if not isinstance(name, str) or not name.strip("\\"):
                raise ValueError("sync_read_overrides requires non-empty memory names")
            if mode not in SYNC_READ_MODES:
                raise ValueError(f"sync_read override for {name} must be one of "
                                 f"{', '.join(SYNC_READ_MODES)}")
            overrides[name.strip("\\")] = mode
        self.sync_read_overrides = overrides
        self.field_decode = field_decode
        self.optimizer = TCOptimizer(opt_level, field_decode=field_decode)
        self.module_name = module_name
        self.mod = mod_def
        self.g = TCNetlist(name=module_name, optimize=True)

        # Yosys net-bit ID (int) -> (tc_node_id, bit_index_in_node)
        self.bit_driver: dict[int, tuple[int, int]] = {}
        # Pre-index cells by output bit ID for peephole pattern matching
        self.cells: dict[str, dict] = mod_def.get("cells", {})
        self.field_planner = FieldPlanner(self.cells.values()) if field_decode else None
        self.bit_to_cell: dict[int, tuple[str, dict]] = {}
        for cname, cdef in self.cells.items():
            cdirs = cdef.get("port_directions", {})
            ccons = cdef.get("connections", {})
            for pname, bits in ccons.items():
                if cdirs.get(pname) == "output" or pname in ("Y", "Q", "y", "q"):
                    for b in bits:
                        if isinstance(b, int):
                            previous = self.bit_to_cell.get(b)
                            if previous is not None and previous[0] != cname:
                                raise ValueError(
                                    f"Unsupported multiple drivers for Yosys bit {b}: "
                                    f"{previous[0]} and {cname}"
                                )
                            self.bit_to_cell[b] = (cname, cdef)

        self.control_enable = (control_enable_lookup(mod_def["ports"], self.bit_to_cell)
                               if field_decode else None)
        self.mapped_cells: set[str] = set()
        self.cell_out_node: dict[str, int | WideValue] = {}
        self._wide_materialize_cache: dict[tuple[SignalSegment, ...], int] = {}
        self._wide_values_seen: set[tuple[int, tuple[SignalSegment, ...]]] = set()
        self._origin_stack: list[str] = []
        self._chunk_group_counts = defaultdict(int)
        self._lowering_annotations: dict[int, dict] = {}
        self.clock_bits: set[int] = set()
        self.clock_port_names: set[str] = set()
        self.seq_cells: list[tuple[str, dict]] = []
        self.wide_registers = {}
        self.seq_nodes: dict[str, tuple[int, str]] = {}  # cname -> (tc_nid, kind)
        self.q_aliases = defaultdict(list)
        self.nonzero_init_bits = set()
        for name, net in mod_def.get("netnames", {}).items():
            init = net.get("attributes", {}).get("init", "")
            self.nonzero_init_bits.update(
                bit for bit, value in zip(net["bits"], reversed(init)) if value == "1"
            )
            if not net.get("hide_name") and self._public_name(name):
                for index, bit in enumerate(net["bits"]):
                    if isinstance(bit, int):
                        self.q_aliases[bit].append((name, index, net))

    # ---------------- Helper: Resolve Yosys bit-vector -> TC node ----------------
    def resolve_value(
        self,
        bits: list,
        target_width: int | None = None,
        signed: bool = False,
    ) -> WideValue:
        """Resolve Yosys bits into a lazy logical value without wide concats."""
        if not bits:
            width = target_width or 1
            value = self._constant_value(0, width)
        else:
            # Ensure every driver cell is mapped first.
            for bit in bits:
                if isinstance(bit, int) and bit not in self.bit_driver:
                    if bit in self.bit_to_cell:
                        cname, _ = self.bit_to_cell[bit]
                        self._map_cell(cname)
                    else:
                        raise RuntimeError(
                            f"Undriven Yosys net bit {bit} in module {self.module_name}"
                        )
            value = self._resolve_exact(bits)

        if target_width is not None and target_width != value.width:
            value = self._resize_value(value, target_width, signed)
        report = self.g.wide_report
        report["maximum_logical_width"] = max(
            report["maximum_logical_width"], value.width
        )
        signature = value.width, value.segments
        if value.width > PHYSICAL_WORD_WIDTH and signature not in self._wide_values_seen:
            self._wide_values_seen.add(signature)
            report["wide_value_count"] += 1
            report["removed_redundant_concat_count"] += max(
                0, len(value.segments) - 1,
            )
        return value

    def _resolve_exact(self, bits: list) -> WideValue:
        is_constant, constant = _is_const_bits(bits)
        if is_constant:
            return self._constant_value(constant, len(bits))

        segments: list[SignalSegment] = []
        index = 0
        while index < len(bits):
            if not isinstance(bits[index], int):
                end = index
                constant = 0
                while end < len(bits) and not isinstance(bits[end], int):
                    if bits[end] == "1":
                        constant |= 1 << (end - index)
                    end += 1
                segments.extend(self._constant_segments(constant, end - index))
                index = end
                continue

            signal, offset = self.bit_driver[bits[index]]
            end = index + 1
            while end < len(bits) and isinstance(bits[end], int):
                next_signal, next_offset = self.bit_driver[bits[end]]
                if next_signal != signal or next_offset != offset + (end - index):
                    break
                end += 1
            segments.append(SignalSegment(signal, offset, end - index))
            index = end
        return WideValue(sum(segment.width for segment in segments), tuple(segments))

    def _constant_segments(self, value: int, width: int) -> list[SignalSegment]:
        segments = []
        offset = 0
        while offset < width:
            chunk_width = min(PHYSICAL_WORD_WIDTH, width - offset)
            chunk_value = (value >> offset) & ((1 << chunk_width) - 1)
            segments.append(SignalSegment(
                self.g.const(chunk_value, chunk_width), 0, chunk_width,
            ))
            offset += chunk_width
        return segments

    def _constant_value(self, value: int, width: int) -> WideValue:
        return WideValue(width, tuple(self._constant_segments(value, width)))

    def _resize_value(self, value: WideValue, target_width: int, signed: bool) -> WideValue:
        if target_width == value.width:
            return value
        if target_width < value.width:
            return value.slice(0, target_width)
        extra = target_width - value.width
        if not signed:
            return WideValue(
                target_width,
                value.segments + tuple(self._constant_segments(0, extra)),
            )
        return value.sign_extend(target_width)

    def _resize(self, nid: int, cur_w: int, target_w: int, signed: bool) -> int:
        """Resize an already-legal physical signal."""
        if cur_w == target_w:
            return nid
        if target_w < cur_w:
            return self.g.slice(nid, 0, target_w)
        ext = target_w - cur_w
        if not signed:
            return self.g.concat2(nid, self.g.const(0, ext))
        msb = self.g.slice(nid, cur_w - 1, 1)
        if ext == 1:
            return self.g.concat2(nid, msb)
        ones = self.g.const((1 << ext) - 1, ext)
        zeros = self.g.const(0, ext)
        sign_fill = self.g.mux(msb, zeros, ones, bits=ext)
        return self.g.concat2(nid, sign_fill)

    def resolve_bits(self, bits: list, target_width: int | None = None, signed: bool = False) -> int:
        """Resolve a physical-width consumer, materializing only demanded bits."""
        value = self.resolve_value(bits, target_width, signed)
        if value.width > PHYSICAL_WORD_WIDTH:
            self._unsupported_wide(
                "physical consumer",
                f"requested logical width {value.width} as one TC signal",
                logical_width=value.width,
            )
        node = materialize_range(
            self.g, value, 0, value.width, cache=self._wide_materialize_cache,
        )
        return node

    def _unsupported_wide(
        self,
        operation: str,
        detail: str,
        *,
        logical_width: int | None = None,
    ) -> None:
        source = self._current_source()
        record = {
            "operation": operation,
            "detail": detail,
            "logical_width": logical_width,
            "physical_limit": PHYSICAL_WORD_WIDTH,
            "source_location": source,
        }
        self.g.wide_report["unsupported_wide_operations"].append(record)
        raise ValueError(
            "Unsupported wide operation:\n"
            f"    operation: {operation}\n"
            f"    detail: {detail}\n"
            f"    physical_limit: {PHYSICAL_WORD_WIDTH}\n"
            f"    source_location: {source}\n"
            "    required_lowering: split the logical value into legal TC signals"
        )

    def _current_source(self) -> str | None:
        for cname in reversed(self._origin_stack):
            attributes = self.cells[cname].get("attributes", {})
            if attributes.get("src"):
                return attributes["src"]
        return None

    def _try_lower_aligned_word_select(
        self,
        cname: str,
        cell_type: str,
        connections: dict,
        params: dict,
        output_width: int,
    ) -> int | None:
        """Lower an element-aligned ``$shift[x]`` into a legal binary MUX tree."""
        a_bits = connections["A"]
        b_bits = connections["B"]
        a_width = _param_int(params, "A_WIDTH", len(a_bits))
        b_width = _param_int(params, "B_WIDTH", len(b_bits))
        y_width = _param_int(params, "Y_WIDTH", output_width)
        if (
            output_width > PHYSICAL_WORD_WIDTH
            or a_width != len(a_bits)
            or b_width != len(b_bits)
            or y_width != output_width
            or output_width < 1
            or a_width % output_width
        ):
            return None

        words = a_width // output_width
        if words < 2:
            return None
        nonnegative = (
            not _param_int(params, "B_SIGNED", 0)
            or not b_bits
            or b_bits[-1] == "0"
        )
        if (output_width & (output_width - 1)) == 0:
            alignment = output_width.bit_length() - 1
            if len(b_bits) < alignment or any(bit != "0" for bit in b_bits[:alignment]):
                return None
            selector_bits = list(b_bits[alignment:])
        else:
            dynamic_bits = [bit for bit in b_bits if isinstance(bit, int)]
            match = self._match_same_cell(dynamic_bits)
            if not match or match[1]["type"] != "$mul":
                return None
            mul_name, mul_cell = match
            mul_params = mul_cell.get("parameters", {})
            mul_a = mul_cell["connections"]["A"]
            mul_b = mul_cell["connections"]["B"]
            ok_constant, multiplier = _is_const_bits(mul_b)
            leading_zeros = next(
                (index for index, bit in enumerate(b_bits) if isinstance(bit, int)),
                len(b_bits),
            )
            if (
                not ok_constant
                or any(bit != "0" for bit in b_bits[:leading_zeros])
                or (multiplier << leading_zeros) != output_width
                or _param_int(mul_params, "A_SIGNED", 0)
                or _param_int(mul_params, "B_SIGNED", 0)
            ):
                return None
            nonnegative = True
            self._map_cell(mul_name)
            selector_bits = list(mul_a)
        while selector_bits and selector_bits[-1] == "0":
            selector_bits.pop()
        if not selector_bits:
            value = self.resolve_value(a_bits)
            return materialize_range(
                self.g, value, 0, output_width,
                cache=self._wide_materialize_cache,
            )
        if any(not isinstance(bit, int) for bit in selector_bits):
            return None
        if _param_int(params, "B_SIGNED", 0) and not nonnegative:
            return None

        selector_width = len(selector_bits)
        leaves = 1 << selector_width
        if leaves > 256:
            return None

        source = self.resolve_value(a_bits)
        level = [
            materialize_range(
                self.g, source, index * output_width, output_width,
                cache=self._wide_materialize_cache,
            )
            if index < words else self.g.const(0, output_width)
            for index in range(leaves)
        ]
        root, count = self._mux_tree(cname, cell_type, "dynamic_word_select", a_width, output_width, selector_bits, level)
        report = self.g.wide_report
        report["dynamic_word_select_count"] += 1
        report["generated_mux_count"] += count
        report["mux_tree_depth"] = max(report["mux_tree_depth"], selector_width)
        report["operations"].append({
            "kind": "aligned_word_select",
            "cell": cname,
            "cell_type": cell_type,
            "logical_width": a_width,
            "physical_width": output_width,
            "word_count": words,
            "selector_width": selector_width,
            "generated_mux_count": count,
            "mux_tree_depth": selector_width,
            "out_of_range_policy": "zero",
            "source_location": self.cells[cname].get("attributes", {}).get("src"),
        })
        return root

    def _wide_arithmetic(self, operator, left, right, *, final_borrow=False):
        subtract = operator == "$sub"
        operation = self.g.sub if subtract else self.g.add
        chunks = []
        steps = []
        incoming = None
        for offset, width in TARGET.chunk_plan(left.width, "sub" if subtract else "add"):
            start = len(self.g.nodes)
            a, b = (materialize_range(self.g, operand, offset, width,
                                      cache=self._wide_materialize_cache)
                    for operand in (left, right))
            if final_borrow and incoming is not None:
                result, outgoing = self._subtract_with_borrow(a, b, width, incoming)
            else:
                partial = operation(a, b, width)
                result = partial
                if incoming is not None:
                    amount = self._resize(incoming, 1, width, signed=False)
                    result = operation(partial, amount, width)
                outgoing = None
                if offset + width < left.width or final_borrow:
                    outgoing = self.g.ltu(a, b, width) if subtract else self.g.ltu(partial, a, width)
                    if incoming is not None:
                        crossed = self.g.ltu(partial, result, width) if subtract else self.g.ltu(result, partial, width)
                        outgoing = self.g.or1(outgoing, crossed)
            steps.append(ChunkStep(offset, width, result, tuple(range(start, len(self.g.nodes))),
                                   incoming, outgoing))
            chunks.append((result, width))
            incoming = outgoing
        self._record_chunks("carry_chain", left.width, steps)
        result = self._wide_result(chunks, left.width)
        return (result, incoming) if final_borrow else result

    def _subtract_with_borrow(self, left, right, width, borrow):
        # Choose between -right and -right-1 before the add. These
        # values are shared by every division step using this divisor.
        addend = self.g.mux(borrow, self.g.neg(right, width), self.g.notw(right, width), bits=width)
        result = self.g.add(left, addend, width)
        # The incoming borrow only affects the comparison when the
        # two words are equal, including when right is all ones.
        equal = self.g.eq(left, right, width)
        less = self.g.ltu(left, right, width)
        return result, self.g.or1(less, self.g.and1(equal, borrow))

    def _mul_u32_full(self, left, right):
        """Preserve the high half by widening before multiplication."""
        zero = self.g.const(0, 32)
        a = self.g.concat2(left, zero)
        b = self.g.concat2(right, zero)
        return self.g.mul(a, b, 64)

    def _mul_u64_full(self, left, right):
        """Return a 128-bit WideValue for the full unsigned 64×64 product."""
        zero64 = self.g.const(0, 64)
        zero32 = self.g.const(0, 32)
        products = (
            self._mul_u32_full(self.g.slice(left, 0, 32),
                               self.g.slice(right, 0, 32)),
            self._mul_u32_full(self.g.slice(left, 0, 32),
                               self.g.slice(right, 32, 32)),
            self._mul_u32_full(self.g.slice(left, 32, 32),
                               self.g.slice(right, 0, 32)),
            self._mul_u32_full(self.g.slice(left, 32, 32),
                               self.g.slice(right, 32, 32)),
        )
        p0, p1, p2, p3 = products

        def shifted_32(product):
            low = self.g.concat2(
                zero32, self.g.slice(product, 0, 32),
            )
            high = self.g.concat2(
                self.g.slice(product, 32, 32), zero32,
            )
            return WideValue.from_signals(((low, 64), (high, 64)))

        terms = (
            WideValue.from_signals(((p0, 64), (zero64, 64))),
            shifted_32(p1),
            shifted_32(p2),
            WideValue.from_signals(((zero64, 64), (p3, 64))),
        )
        result = self._constant_value(0, 128)
        for term in terms:
            result = self._wide_arithmetic("$add", result, term)
        return result

    def _wide_limb(self, value, index):
        offset = index * PHYSICAL_WORD_WIDTH
        remaining = value.width - offset
        if remaining <= 0:
            return self.g.const(0, PHYSICAL_WORD_WIDTH)
        part = value.slice(offset, min(PHYSICAL_WORD_WIDTH, remaining))
        part = self._resize_value(part, PHYSICAL_WORD_WIDTH, signed=False)
        return materialize_range(
            self.g, part, 0, PHYSICAL_WORD_WIDTH,
            cache=self._wide_materialize_cache,
        )

    def _wide_multiply(self, left, right):
        width = left.width
        limbs = (width + PHYSICAL_WORD_WIDTH - 1) // PHYSICAL_WORD_WIDTH
        left_limbs = [self._wide_limb(left, i) for i in range(limbs)]
        right_limbs = [self._wide_limb(right, i) for i in range(limbs)]
        result = self._constant_value(0, width)
        for i, a in enumerate(left_limbs):
            if self.g._const_value(a) == 0:
                continue
            for j, b in enumerate(right_limbs[:limbs - i]):
                if self.g._const_value(b) == 0:
                    continue
                offset = (i + j) * PHYSICAL_WORD_WIDTH
                remaining = width - offset
                if remaining <= PHYSICAL_WORD_WIDTH:
                    x = self.g.slice(a, 0, remaining)
                    y = self.g.slice(b, 0, remaining)
                    term = WideValue.from_signals(((self.g.mul(x, y, remaining), remaining),))
                else:
                    term = self._mul_u64_full(a, b).slice(0, min(remaining, 2 * PHYSICAL_WORD_WIDTH))
                if offset:
                    term = self._constant_value(0, offset).concatenate(term)
                term = self._resize_value(term, width, signed=False)
                result = self._wide_arithmetic("$add", result, term)
        return result

    def _wide_negate(self, value):
        return self._wide_arithmetic(
            "$sub", self._constant_value(0, value.width), value,
        )

    def _wide_unsigned_divmod(self, dividend, divisor):
        width = dividend.width
        word = PHYSICAL_WORD_WIDTH
        remaining = width - word
        # Divide the first physical word in one native step. A divisor
        # with any higher bit set exceeds this entire dividend prefix.
        cache = self._wide_materialize_cache
        prefix = materialize_range(self.g, dividend, remaining, word, cache=cache)
        low_divisor = materialize_range(self.g, divisor, 0, word, cache=cache)
        wide_divisor = self._wide_nonzero(divisor.slice(word, remaining))
        high_quotient = self.g.switch(
            self.g.not1(wide_divisor), self.g.div(prefix, low_divisor, word),
        )
        prefix_remainder = self.g.mux(
            wide_divisor, self.g.mod(prefix, low_divisor, word), prefix, bits=word,
        )
        remainder = self._resize_value(
            WideValue.from_signals(((prefix_remainder, word),)), width, signed=False,
        )
        quotient_bits = [None] * remaining
        for bit_index in reversed(range(remaining)):
            # The shifted remainder fits in width bits: it cannot exceed
            # the dividend prefix processed so far, including the new bit.
            shifted = dividend.slice(bit_index, 1).concatenate(remainder.slice(0, width - 1))
            difference, borrow = self._wide_arithmetic(
                "$sub", shifted, divisor, final_borrow=True,
            )
            quotient_bits[bit_index] = self.g.not1(borrow)
            remainder = self._wide_mux_value(borrow, difference, shifted, width)

        chunks = []
        for offset, chunk_width in TARGET.chunk_plan(remaining, "port"):
            chunk = self.g.concat_many(quotient_bits[offset:offset + chunk_width])
            chunks.append((chunk, chunk_width))
        # With a zero divisor each subtraction succeeds and leaves the
        # running dividend prefix intact, matching the native primitives.
        chunks.append((high_quotient, word))
        return WideValue.from_signals(chunks), remainder

    @staticmethod
    def _trim_sign_bits(bits):
        width = len(bits)
        while width > 1 and bits[width - 1] == bits[width - 2]:
            width -= 1
        return bits[:width]

    def _unsigned_power_of_two_divmod(self, dividend, width, shift, quotient):
        value = self.resolve_value(dividend)
        if quotient and shift < value.width:
            result = value.slice(shift, value.width - shift)
        elif not quotient and shift:
            result = value.slice(0, min(shift, value.width))
        else:
            result = self._constant_value(0, 1)
        result = self._resize_value(result, width, signed=False)
        if width <= PHYSICAL_WORD_WIDTH:
            return materialize_range(self.g, result, 0, width, cache=self._wide_materialize_cache)
        return result

    def _wide_divmod(self, left, right, signed, quotient):
        if not signed:
            q, r = self._wide_unsigned_divmod(left, right)
            return q if quotient else r

        width = left.width
        cache = self._wide_materialize_cache
        left_sign = materialize_range(self.g, left, width - 1, 1, cache=cache)
        right_sign = materialize_range(self.g, right, width - 1, 1, cache=cache)
        abs_left = self._wide_mux_value(left_sign, left, self._wide_negate(left), width)
        abs_right = self._wide_mux_value(right_sign, right, self._wide_negate(right), width)
        q, r = self._wide_unsigned_divmod(abs_left, abs_right)
        result = q if quotient else r
        sign = self.g.xor1(left_sign, right_sign) if quotient else left_sign
        return self._wide_mux_value(sign, result, self._wide_negate(result), width)

    def _map_divmod(self, a_bits, b_bits, width, signed, quotient):
        constant, divisor = _is_const_bits(b_bits)
        if not signed and constant and divisor > 0 and divisor.bit_count() == 1:
            return self._unsigned_power_of_two_divmod(a_bits, width, divisor.bit_length() - 1, quotient)

        if signed and max(len(a_bits), len(b_bits), width) > PHYSICAL_WORD_WIDTH:
            a_bits, b_bits = self._trim_sign_bits(a_bits), self._trim_sign_bits(b_bits)
        # Signed native division can also serve wider outputs. Carry the
        # quotient's actual sign into the extension when its magnitude
        # is exactly 2**(op_w - 1).
        context_width = min(width, PHYSICAL_WORD_WIDTH) if signed else width
        op_w = max(len(a_bits), len(b_bits), context_width)
        if op_w > PHYSICAL_WORD_WIDTH:
            # Retain one extra sign bit if the output can represent
            # MIN / -1 without signed overflow.
            if signed and width > op_w:
                op_w += 1
            a = self.resolve_value(a_bits, op_w, signed=signed)
            b = self.resolve_value(b_bits, op_w, signed=signed)
            res = self._wide_divmod(a, b, signed, quotient)
            return self._resize_value(res, width, signed=signed)
        a = self.resolve_bits(a_bits, op_w, signed=signed)
        b = self.resolve_bits(b_bits, op_w, signed=signed)
        if signed:
            sa = self.g.slice(a, op_w - 1, 1)
            sb = self.g.slice(b, op_w - 1, 1)
            abs_a = self.g.mux(sa, a, self.g.neg(a, op_w), bits=op_w)
            abs_b = self.g.mux(sb, b, self.g.neg(b, op_w), bits=op_w)
            if quotient:
                q = self.g.div(abs_a, abs_b, op_w)
                q_neg = self.g.xor1(sa, sb)
                res = self.g.mux(q_neg, q, self.g.neg(q, op_w), bits=op_w)
                if width > op_w:
                    overflow = self.g.and1(
                        self.g.eq(a, self.g.const(1 << (op_w - 1), op_w), op_w),
                        self.g.eq(b, self.g.const(-1, op_w), op_w),
                    )
                    sign = self.g.and1(
                        self.g.slice(res, op_w - 1, 1), self.g.not1(overflow),
                    )
                    value = WideValue.from_signals(((res, op_w), (sign, 1)))
                else:
                    value = WideValue.from_signals(((res, op_w),))
            else:
                r = self.g.mod(abs_a, abs_b, op_w)
                res = self.g.mux(sa, r, self.g.neg(r, op_w), bits=op_w)
                value = WideValue.from_signals(((res, op_w),))
        else:
            res = self.g.div(a, b, op_w) if quotient else self.g.mod(a, b, op_w)
            value = WideValue.from_signals(((res, op_w),))
        out = self._resize_value(value, width, signed=signed)
        if width <= PHYSICAL_WORD_WIDTH:
            return materialize_range(self.g, out, 0, width, cache=self._wide_materialize_cache)
        return out

    def _static_shift(self, value, distance, fill):
        width = value.width
        distance = max(-width, min(distance, width))
        if not distance:
            return value
        count = abs(distance)
        padding = (self._constant_value(0, count) if fill is None else
                   self._resize_value(fill, count, signed=True))
        if count == width:
            return padding
        if distance < 0:
            return padding.concatenate(value.slice(0, width-count))
        return value.slice(count, width-count).concatenate(padding)

    def _shift_stages(self, source, amount, *, left=False, fill=None):
        result = source
        width = source.width
        count = min(amount.width, (width - 1).bit_length())
        for index in range(count):
            control = materialize_range(self.g, amount, index, 1, cache=self._wide_materialize_cache)
            bit = self.g._const_value(control)
            if bit == 0:
                continue
            distance = -(1 << index) if left else 1 << index
            shifted = self._static_shift(result, distance, fill)
            if bit == 1:
                result = shifted
            else:
                merged = self._wide_mux_value(control, result, shifted, width, structure_kind="barrel_shifter")
                result = merged if isinstance(merged, WideValue) else WideValue.from_signals([(merged, width)])
        if amount.width > count:
            too_large = self._wide_nonzero(amount.slice(count, amount.width-count))
            bit = self.g._const_value(too_large)
            if bit != 0:
                all_fill = self._static_shift(source, width, fill)
                if bit == 1:
                    return all_fill
                merged = self._wide_mux_value(too_large, result, all_fill, width, structure_kind="barrel_shifter")
                return merged if isinstance(merged, WideValue) else WideValue.from_signals([(merged, width)])
        return result

    def _wide_shift(self, kind, conns, width, a_signed, b_signed):
        shift_left = kind in ("$shl", "$sshl")
        arithmetic = kind == "$sshr" and a_signed
        directional = kind in ("$shift", "$shiftx") and b_signed
        source = self.resolve_value(conns["A"], max(width, len(conns["A"])),
                                    signed=a_signed and kind != "$shiftx")
        fill = source.slice(source.width - 1, 1) if arithmetic else None
        known, distance = _is_const_bits(conns["B"])
        if known:
            if directional and distance & (1 << (len(conns["B"])-1)):
                distance -= 1 << len(conns["B"])
            result = self._static_shift(source, -distance if shift_left else distance, fill)
        else:
            amount = self.resolve_value(conns["B"])
            if directional:
                sign = materialize_range(self.g, amount, amount.width-1, 1, cache=self._wide_materialize_cache)
                if amount.width <= PHYSICAL_WORD_WIDTH:
                    physical = materialize_range(self.g, amount, 0, amount.width, cache=self._wide_materialize_cache)
                    magnitude = WideValue.from_signals([(self.g.neg(physical, amount.width), amount.width)])
                else:
                    magnitude = self._wide_arithmetic(
                        "$sub", self._constant_value(0, amount.width), amount,
                    )
                positive = self._shift_stages(source, amount)
                negative = self._shift_stages(source, magnitude, left=True)
                result = self._wide_mux_value(sign, positive, negative, source.width, structure_kind="barrel_shifter")
                if isinstance(result, int):
                    result = WideValue.from_signals([(result, source.width)])
            else:
                result = self._shift_stages(source, amount, left=shift_left, fill=fill)
        return result.slice(0, width)

    def _port_bundle(self, name, definition, used_labels):
        bits = definition["bits"]
        size = len(bits)
        direction = definition["direction"]
        kind = "cc_input" if direction == "input" else "cc_output"
        chunks = []
        refs = []
        for offset, width in TARGET.chunk_plan(size, "port"):
            label = name
            if width != size:
                label = f"{name}[{offset + width - 1}:{offset}]"
                while label in used_labels:
                    label += "_"
                used_labels.add(label)
            part = bits[offset:offset + width]
            if direction == "input":
                node = self.g.cc_input(width, label=label)
                self._register_output_bits(part, node)
            else:
                data = self.resolve_bits(part, width)
                enable = self.control_enable(part) if self.control_enable else None
                if enable is not None:
                    # Route the shared validity decision into the first consumer
                    # of each encoded control, before simulation can branch on it.
                    flag, invert = enable
                    select = self.resolve_bits([flag], 1)
                    zero = self.g.const(0, width)
                    lo, hi = (data, zero) if invert else (zero, data)
                    data = self.g.mux(select, lo, hi, bits=width)
                node = self.g.cc_output(data, width, label=label)
            chunks.append((label, offset, width))
            refs.append(PhysicalChunk(node, offset, width))
        PhysicalBundle(size, tuple(refs)).validate(self.g, port_kind=kind)
        self.g.port_bundles[name] = PortBundle(name, direction, size, tuple(chunks))
        report = self.g.wide_report
        report["maximum_logical_width"] = max(report["maximum_logical_width"], size)

    def _wide_result(self, chunks: list[tuple[int, int]], width: int) -> int | WideValue:
        if width <= PHYSICAL_WORD_WIDTH:
            return chunks[0][0]
        return WideValue.from_signals(chunks)

    def _mux_tree(self, cell, operator, label, logical_width, width, selector_bits, level, *, offset=0):
        steps = []
        generated = 0
        depth = len(selector_bits)
        valid = None
        if self.control_enable is not None and label == "dynamic_word_select":
            # Keep the validity dependency ahead of the lookup, including
            # the first branch that O2 may form from the top selector bit.
            # Avoid a cycle if a comparison consumes this table's output.
            enable = self.control_enable(selector_bits, available=self.bit_driver)
            if enable is not None:
                flag, invert = enable
                source = self.resolve_bits([flag], 1)
                valid = self.g.not1(source) if invert else source
        for bit_index, selector_bit in enumerate(selector_bits):
            select = self.resolve_bits([selector_bit], 1)
            if valid is not None:
                select = self.g.and1(select, valid)
            next_level = []
            for index in range(0, len(level), 2):
                inputs = select, level[index], level[index+1]
                node = self.g.mux(*inputs, bits=width)
                next_level.append(node)
                output = self.g.nodes[node]
                physical = output["kind"] in ("mux_word", "mux_bit") and tuple(output["inputs"]) == inputs
                span = 1 << bit_index
                selection = index * span, (index + 2) * span
                disposition = "mux" if physical else "alias" if node in inputs else (
                    "constant_folded" if self.g._const_value(node) is not None else "simplified"
                )
                steps.append(MuxStep(bit_index, selection, inputs, node, node if physical else None, disposition))
                if physical:
                    generated += 1
                    self._lowering_annotations[node] = {
                        "lowering": label, "source_cell": cell, "cell_type": operator,
                        "word_width": width, "logical_source_width": logical_width,
                        "selector_bit": bit_index, "mux_tree_depth": depth,
                        "selection_range": selection, "output_offset": offset,
                    }
            level = next_level
        if steps:
            group = cell if offset == 0 else (cell, offset)
            self.g.mux_lowerings[group] = MuxLowering(
                self.module_name, cell, operator, self.cells[cell].get("attributes", {}).get("src"),
                logical_width, width, depth, tuple(steps), output_offset=offset,
            )
        return level[0], generated

    def _lower_bmux(self, cname, connections, params, output_width):
        a_bits = connections["A"]
        selector = list(connections["S"])
        words, remainder = divmod(len(a_bits), output_width)
        if (remainder or not words or words & (words-1) or words.bit_length()-1 != len(selector)
                or _param_int(params, "WIDTH", output_width) != output_width
                or _param_int(params, "S_WIDTH", len(selector)) != len(selector)):
            raise ValueError(f"{self.module_name}.{cname}: malformed binary MUX width")
        source = self.resolve_value(a_bits)
        known, index = _is_const_bits(selector)
        if known:
            return source.slice(index * output_width, output_width)
        while selector and selector[-1] in ("0", "x", "z"):
            selector.pop()
        leaves = 1 << len(selector)
        if leaves > 256:
            raise ValueError(f"{self.module_name}.{cname}: binary MUX search budget exceeded ({leaves} arms)")
        chunks = []
        count = 0
        for offset, width in TARGET.chunk_plan(output_width, "mux_word"):
            level = [
                materialize_range(self.g, source, index * output_width + offset, width,
                                  cache=self._wide_materialize_cache)
                for index in range(leaves)
            ]
            root, generated = self._mux_tree(
                cname, "$bmux", "dynamic_word_select", len(a_bits), width, selector, level, offset=offset,
            )
            count += generated
            chunks.append((root, width))
        report = self.g.wide_report
        report["dynamic_word_select_count"] += 1
        report["generated_mux_count"] += count
        report["mux_tree_depth"] = max(report["mux_tree_depth"], len(selector))
        report["operations"].append({
            "kind": "bmux_word_select", "cell": cname, "cell_type": "$bmux",
            "logical_width": len(a_bits), "physical_width": max(width for _, width in chunks),
            "word_count": words, "selector_width": len(selector), "generated_mux_count": count,
            "mux_tree_depth": len(selector), "out_of_range_policy": "zero",
            "source_location": self.cells[cname].get("attributes", {}).get("src"),
        })
        return self._wide_result(chunks, output_width)

    def _try_lower_dynamic_window(
        self,
        cname: str,
        cell_type: str,
        connections: dict,
        params: dict,
        output_width: int,
    ) -> int | None:
        """Lower a small arbitrary dynamic slice into a legal window MUX tree."""
        a_bits = connections["A"]
        b_bits = list(connections["B"])
        a_width = _param_int(params, "A_WIDTH", len(a_bits))
        y_width = _param_int(params, "Y_WIDTH", output_width)
        if (
            a_width != len(a_bits)
            or y_width != output_width
            or output_width > PHYSICAL_WORD_WIDTH
            or a_width <= PHYSICAL_WORD_WIDTH
        ):
            return None
        signed_selector = _param_int(params, "B_SIGNED", 0)
        selector_bits = list(b_bits)
        if signed_selector and selector_bits and selector_bits[-1] != "0":
            width = len(selector_bits)
            while width > 1 and selector_bits[width - 2] == selector_bits[width - 1]:
                width -= 1
            selector_bits = selector_bits[:width]
        else:
            signed_selector = False
            while selector_bits and selector_bits[-1] == "0":
                selector_bits.pop()
        if (
            not selector_bits
            or any(not isinstance(bit, int) for bit in selector_bits)
            or len(selector_bits) > 8
        ):
            return None

        source = self.resolve_value(a_bits)
        leaves = 1 << len(selector_bits)
        level = []
        for index in range(leaves):
            if signed_selector and index & (1 << (len(selector_bits) - 1)):
                offset = index - (1 << len(selector_bits))
            else:
                offset = index
            value = self._dynamic_window_value(source, offset, output_width)
            window = materialize_range(
                self.g, value, 0, output_width,
                cache=self._wide_materialize_cache,
            )
            level.append(window)

        root, count = self._mux_tree(cname, cell_type, "dynamic_window_select", a_width, output_width, selector_bits, level)
        report = self.g.wide_report
        report["dynamic_window_select_count"] += 1
        report["generated_mux_count"] += count
        report["mux_tree_depth"] = max(report["mux_tree_depth"], len(selector_bits))
        report["operations"].append({
            "kind": "dynamic_window_select",
            "cell": cname,
            "cell_type": cell_type,
            "logical_width": a_width,
            "physical_width": output_width,
            "selector_width": len(selector_bits),
            "signed_selector": signed_selector,
            "generated_mux_count": count,
            "mux_tree_depth": len(selector_bits),
            "out_of_range_policy": "zero",
            "source_location": self.cells[cname].get("attributes", {}).get("src"),
        })
        return root

    def _dynamic_window_value(
        self,
        source: WideValue,
        offset: int,
        width: int,
    ) -> WideValue:
        """Return one zero-padded dynamic window under the project X=zero policy."""
        if offset >= source.width or offset <= -width:
            return self._constant_value(0, width)
        if offset < 0:
            zero_bits = min(width, -offset)
            remaining = width - zero_bits
            available = min(remaining, source.width)
            high = source.slice(0, available)
            if available < remaining:
                high = self._resize_value(high, remaining, signed=False)
            return WideValue(
                width,
                tuple(self._constant_segments(0, zero_bits)) + high.segments,
            )
        available = min(width, source.width - offset)
        value = source.slice(offset, available)
        if available < width:
            value = self._resize_value(value, width, signed=False)
        return value

    def _wide_unary_value(self, operation, value: WideValue, width: int) -> int | WideValue:
        chunks = materialize_chunks(
            self.g, value, cache=self._wide_materialize_cache,
        )
        return self._wide_result(
            [(operation(node, chunk_width), chunk_width)
             for node, chunk_width in chunks],
            width,
        )

    def _wide_binary_value(
        self,
        operation,
        left: WideValue,
        right: WideValue,
        width: int,
    ) -> int | WideValue:
        a_chunks = materialize_chunks(
            self.g, left, cache=self._wide_materialize_cache,
        )
        b_chunks = materialize_chunks(
            self.g, right, cache=self._wide_materialize_cache,
        )
        chunks = []
        steps = []
        offset = 0
        for (a, a_width), (b, b_width) in zip(a_chunks, b_chunks, strict=True):
            if a_width != b_width:
                raise AssertionError("Wide operand chunk widths differ")
            start = len(self.g.nodes)
            result = operation(a, b, a_width)
            chunks.append((result, a_width))
            steps.append(ChunkStep(offset, a_width, result, (result,) if result >= start else ()))
            offset += a_width
        if len(steps) > 1 and self._origin_stack:
            self._record_chunks("parallel_slice", width, steps)
        return self._wide_result(chunks, width)

    def _wide_mux_value(
        self,
        select: int,
        in0: WideValue,
        in1: WideValue,
        width: int,
        *,
        structure_kind="parallel_slice",
    ) -> int | WideValue:
        a_chunks = materialize_chunks(
            self.g, in0, cache=self._wide_materialize_cache,
        )
        b_chunks = materialize_chunks(
            self.g, in1, cache=self._wide_materialize_cache,
        )
        chunks = []
        steps = []
        offset = 0
        for (a, size), (b, b_width) in zip(a_chunks, b_chunks, strict=True):
            if size != b_width:
                raise AssertionError("Wide MUX arm chunk widths differ")
            node = self.g.mux(select, a, b, bits=size)
            live = self.g.nodes[node]["kind"] in ("mux_bit", "mux_word") and self.g.nodes[node]["inputs"] == [select, a, b]
            steps.append(ChunkStep(offset, size, node, (node,) if live else (), select))
            chunks.append((node, size))
            offset += size
        if len(steps) > 1 and self._origin_stack:
            self._record_chunks(structure_kind, width, steps)
        return self._wide_result(chunks, width)

    def _record_chunks(self, kind, width, steps):
        cell = self._origin_stack[-1]
        # Each stage of a PMUX or barrel shifter owns a separate ordered group.
        key = (cell, self._chunk_group_counts[cell])
        self._chunk_group_counts[cell] += 1
        self.g.chunk_lowerings[key] = ChunkLowering(
            cell, self.cells[cell]["type"], kind, width, tuple(steps), stage=key[1],
        )

    def _wide_nonzero(self, value: WideValue) -> int:
        terms = []
        for node, width in materialize_chunks(
            self.g, value, cache=self._wide_materialize_cache,
        ):
            terms.append(self.g.not1(self.g.eq(node, self.g.const(0, width), width)))
        result = terms[0]
        for term in terms[1:]:
            result = self.g.or1(result, term)
        return result

    def _wide_all_ones(self, value: WideValue) -> int:
        terms = []
        for node, width in materialize_chunks(
            self.g, value, cache=self._wide_materialize_cache,
        ):
            terms.append(self.g.eq(
                node, self.g.const((1 << width) - 1, width), width,
            ))
        result = terms[0]
        for term in terms[1:]:
            result = self.g.and1(result, term)
        return result

    def _wide_parity(self, value: WideValue) -> int:
        parity = None
        for node, width in materialize_chunks(
            self.g, value, cache=self._wide_materialize_cache,
        ):
            bits = [self.g.slice(node, index, 1) for index in range(width)]
            while len(bits) > 1:
                bits = [
                    self.g.xor1(bits[index], bits[index + 1])
                    if index + 1 < len(bits) else bits[index]
                    for index in range(0, len(bits), 2)
                ]
            parity = bits[0] if parity is None else self.g.xor1(parity, bits[0])
        return parity

    def _decode_fields(self, left, right, width, signed):
        """Match a constant directly against the source bits, including split fields."""
        known, pattern = _is_const_bits(right)
        if not known:
            known, pattern = _is_const_bits(left)
            if not known:
                return None
            left, right = right, left
        if signed and right[-1] == "1":
            pattern -= 1 << len(right)
        value = self.resolve_value(left, width, signed=signed)
        terms = []
        # Each segment is a contiguous source slice or a repeated sign bit.
        # Reuse the same physical slice and comparison across instruction hits.
        offset = 0
        for segment in value.segments:
            remaining = segment.width
            while remaining:
                size = min(PHYSICAL_WORD_WIDTH, remaining)
                source = materialize_range(self.g, value, offset, size, cache=self._wide_materialize_cache)
                expected = (pattern >> offset) & ((1 << size) - 1)
                terms.append((source, size, expected))
                offset += size
                remaining -= size
        if len(terms) > 1 and len(left) == len(right) == width:
            ranges = self.field_planner.plan_ranges(left, [field[1] for field in terms])
            packed = []
            cursor = 0
            for start, count in ranges:
                packed.extend(terms[cursor:start])
                group = terms[start:start + count]
                size = sum(field[1] for field in group)
                source = self.g.concat_many([field[0] for field in group])
                expected = 0
                offset = 0
                for _, part_width, part_value in group:
                    expected |= part_value << offset
                    offset += part_width
                packed.append((source, size, expected))
                cursor = start + count
            packed.extend(terms[cursor:])
            terms = packed
        return terms

    def _field_match(self, source, size, expected):
        if size == 1:
            return source if expected else self.g.not1(source)
        return self.g.eq(source, self.g.const(expected, size), size)

    @staticmethod
    def _gate_tree(terms, binary, ternary):
        while len(terms) > 1:
            level = []
            for start in range(0, len(terms), 3):
                group = terms[start:start + 3]
                if len(group) == 3:
                    level.append(ternary(*group))
                elif len(group) == 2:
                    level.append(binary(*group))
                else:
                    level.append(group[0])
            terms = level
        return terms[0]

    def _decode_constant(self, left, right, width, signed):
        fields = self._decode_fields(left, right, width, signed)
        if fields is None:
            return None
        return self._gate_tree([self._field_match(*f) for f in fields], self.g.and1, self.g.and3)

    def _field_union(self, rows):
        """Factor a disjunction of field matches, sharing common prefixes."""
        branches = defaultdict(list)
        for row in rows:
            branches[row[0]].append(row[1:])
        # Identical suffixes allow multiple field values to share one predicate.
        groups = defaultdict(set)
        for (source, size, value), tails in branches.items():
            # A match with no remaining constraints subsumes longer matches.
            suffix = self._field_union(tails) if all(tails) else None
            groups[source, size, suffix].add(value)
        terms = []
        for (source, size, suffix), values in groups.items():
            domain = 1 << size
            if len(values) == domain:
                if suffix is None:
                    return self.g.const(1, 1)
                terms.append(suffix)
                continue
            invert = len(values) > domain // 2
            if invert:
                values = set(range(domain)) - values
            matches = [self._field_match(source, size, v) for v in sorted(values)]
            test = self._gate_tree(matches, self.g.or1, self.g.or3)
            if invert:
                test = self.g.not1(test)
            terms.append(test if suffix is None else self.g.and1(test, suffix))
        return self._gate_tree(terms, self.g.or1, self.g.or3)

    def _decode_union(self, bits):
        """Recognize bounded one-bit OR trees of constant comparisons only."""
        pending = list(bits)
        seen = set()
        comparisons = []
        while pending:
            bit = pending.pop()
            if bit in seen:
                continue
            seen.add(bit)
            # Bound speculative walks on non-decoder logic and shared DAGs.
            if len(seen) > 512:
                return None
            _, cell = self.bit_to_cell.get(bit, (None, None))
            if cell is None:
                return None
            ports = cell["connections"]
            if ports.get("Y") != [bit]:
                return None
            kind = cell["type"]
            if kind in ("$or", "$logic_or") and len(ports["A"]) == len(ports["B"]) == 1:
                pending.extend((ports["B"][0], ports["A"][0]))
            elif kind in ("$reduce_or", "$reduce_bool"):
                pending.extend(reversed(ports["A"]))
            elif kind in ("$eq", "$eqx") and len(ports["A"]) == len(ports["B"]):
                left, right = ports["A"], ports["B"]
                if not (_is_const_bits(right)[0] or _is_const_bits(left)[0]):
                    return None
                comparisons.append((left, right))
            else:
                return None
        if len(comparisons) < 8:
            return None
        rows = []
        for left, right in comparisons:
            fields = self._decode_fields(left, right, len(left), False)
            if not fields or len(fields) > 16:
                return None
            # Preserve the low prefix even when its driver is fragmented.
            # Put a wider high qualifier before a narrow inner selector.
            if fields[0][1] > 8:
                # Group by the remaining qualifiers before combining hits.
                fields.append(fields.pop(0))
            elif len(fields) >= 3 and fields[-1][1] > fields[-2][1]:
                fields[-1], fields[-2] = fields[-2], fields[-1]
            rows.append(fields)
        return self._field_union(rows)

    def _wide_equal(self, left: WideValue, right: WideValue) -> int:
        a_chunks = materialize_chunks(
            self.g, left, cache=self._wide_materialize_cache,
        )
        b_chunks = materialize_chunks(
            self.g, right, cache=self._wide_materialize_cache,
        )
        result = self.g.const(1, 1)
        for (a, width), (b, other_width) in zip(a_chunks, b_chunks, strict=True):
            if width != other_width:
                raise AssertionError("Wide comparison chunk widths differ")
            result = self.g.and1(result, self.g.eq(a, b, width))
        return result

    def _wide_less(self, left: WideValue, right: WideValue, signed: bool) -> int:
        a_chunks = materialize_chunks(
            self.g, left, cache=self._wide_materialize_cache,
        )
        b_chunks = materialize_chunks(
            self.g, right, cache=self._wide_materialize_cache,
        )
        less = self.g.const(0, 1)
        for index, ((a, width), (b, other_width)) in enumerate(zip(a_chunks, b_chunks, strict=True)):
            if width != other_width:
                raise AssertionError("Wide comparison chunk widths differ")
            comparator = self.g.lts if signed and index == len(a_chunks) - 1 else self.g.ltu
            chunk_less = comparator(a, b, width)
            if index == 0:
                less = chunk_less
            else:
                less = self.g.mux(self.g.eq(a, b, width), chunk_less, less)
        return less

    def _register_output_bits(self, bits: list, value: int | WideValue):
        for i, bit in enumerate(bits):
            if not isinstance(bit, int):
                continue
            if isinstance(value, int):
                self.bit_driver[bit] = (value, i)
                continue
            logical = 0
            for segment in value.segments:
                if logical <= i < logical + segment.width:
                    self.bit_driver[bit] = (
                        segment.signal,
                        segment.offset if segment.repeated_bit else segment.offset + i - logical,
                    )
                    break
                logical += segment.width
            else:
                raise AssertionError(f"No physical segment for logical bit {i}")

    # ---------------- Pattern Matchers for Native TC Primitives ----------------
    def _match_same_cell(self, bits: list) -> tuple[str, dict] | None:
        """If `bits` is the exact full output of a single cell, return (cname, cdef)."""
        if not bits or not all(isinstance(b, int) for b in bits):
            return None
        first = self.bit_to_cell.get(bits[0])
        if not first:
            return None
        cname, cdef = first
        ybits = cdef["connections"].get("Y") or cdef["connections"].get("y")
        if ybits == bits:
            return cname, cdef
        return None

    def _is_q_plus_one(self, bits: list, q_bits: list) -> bool:
        """Check if `bits` is driven by `$add(q, 1)` or `$add(1, q)`."""
        c = self._match_same_cell(bits)
        if not c or c[1]["type"] != "$add":
            return False
        ca = c[1]["connections"]["A"]
        cb = c[1]["connections"]["B"]
        ok_a, va = _is_const_bits(ca)
        ok_b, vb = _is_const_bits(cb)
        if ca == q_bits and ok_b and vb == 1:
            return True
        if cb == q_bits and ok_a and va == 1:
            return True
        return False

    @staticmethod
    def _public_name(name: str) -> bool:
        return bool(name) and all(not part.startswith("$") for part in name.split("."))

    def _seq_label(self, cname: str, cdef: dict, q_bits: list, ordinal: int) -> str:
        hdlname = ".".join(cdef.get("attributes", {}).get("hdlname", "").split())
        if self._public_name(hdlname):
            return hdlname
        if self._public_name(cname):
            return cname

        candidates = []
        width = len(q_bits)
        for name, index, net in self.q_aliases[q_bits[0]]:
            bits = net["bits"]
            if bits[index:index + width] != q_bits:
                continue
            whole = width == len(bits)
            label = name
            if not whole:
                first, last = index, index + width - 1
                if net.get("upto"):
                    first, last = len(bits) - 1 - first, len(bits) - 1 - last
                offset = net.get("offset", 0)
                label += f"[{last + offset}:{first + offset}]" if width > 1 else f"[{first + offset}]"
            candidates.append((not whole, len(name), name, label))
        if candidates:
            return min(candidates)[-1]

        scope = cname.rpartition(".")[0]
        prefix = scope + "." if self._public_name(scope) else ""
        return f"{prefix}reg_{ordinal}"

    # ---------------- Main Entry ----------------
    def map_module(self) -> TCNetlist:
        ports = self.mod.get("ports", {})
        used_labels = set(ports)
        for name, port in ports.items():
            if port["direction"] not in ("input", "output"):
                raise ValueError(f"Unsupported bidirectional port {self.module_name}.{name}")
            if port["direction"] == "input":
                for bit in port["bits"]:
                    if bit in self.bit_to_cell:
                        raise ValueError(
                            f"Unsupported multiple drivers for port {name} bit {bit}: "
                            f"input and {self.bit_to_cell[bit][0]}"
                        )

        # Step 1: Identify all sequential cells & the single implicit clock net
        seq_types = {"$dff", "$dffe", "$sdff", "$sdffe", "$sdffce", "tc_counter"}
        for cname, cdef in self.cells.items():
            if cdef["type"] in {"$adff", "$adffe"}:
                raise ValueError(f"{self.module_name}.{cname}: asynchronous reset is unsupported")
            if cdef["type"] in seq_types:
                if not _param_int(cdef.get("parameters", {}), "CLK_POLARITY", 1):
                    raise ValueError(f"{self.module_name}.{cname}: falling-edge clock is unsupported")
                self.seq_cells.append((cname, cdef))
                clk_conn = cdef["connections"].get("CLK") or cdef["connections"].get("clk") or []
                for b in clk_conn:
                    if isinstance(b, int):
                        self.clock_bits.add(b)

        from .tc_ram import memory_ports, wire_memories
        memories = memory_ports(self)
        if len(self.clock_bits) > 1:
            raise ValueError(
                f"Module '{self.module_name}' uses {len(self.clock_bits)} distinct clocks; "
                "Turing Complete supports a single implicit global clock."
            )

        # Step 2: Create cc_input nodes (skipping the single implicit clock port!)
        for pname, pdef in ports.items():
            if pdef["direction"] != "input":
                continue
            bits = pdef["bits"]
            if len(bits) == 1 and isinstance(bits[0], int) and bits[0] in self.clock_bits:
                self.clock_port_names.add(pname)
                continue
            self._port_bundle(pname, pdef, used_labels)

        # Step 3: Pre-create sequential nodes (register_word / register_bit / counter)
        # so combinational feedback loops break cleanly!
        def q_signal(cell):
            conns = cell["connections"]
            return conns.get("Q") or conns["q"]

        seq_order = sorted(self.seq_cells, key=lambda entry: tuple(map(str, q_signal(entry[1]))))
        ordinals = {name: ordinal for ordinal, (name, _) in enumerate(seq_order)}
        for cname, cdef in self.seq_cells:
            ctype = cdef["type"]
            q_bits = q_signal(cdef)
            if self.nonzero_init_bits.intersection(q_bits):
                raise ValueError(f"{self.module_name}.{cname}: nonzero register initialization is unsupported")
            w = len(q_bits)
            if not TARGET.supports_component("register_word", {"width": w}):
                if ctype == "tc_counter":
                    self._unsupported_wide(ctype, f"native counter width {w}", logical_width=w)
                chunks = []
                label = self._seq_label(cname, cdef, q_bits, ordinals[cname])
                for offset, width in TARGET.chunk_plan(w, "register_word"):
                    rid = self.g.register(width, label=f"{label}[{offset + width - 1}:{offset}]")
                    chunks.append((rid, width))
                self.wide_registers[cname] = chunks
                self._register_output_bits(q_bits, WideValue.from_signals(chunks))
                self.mapped_cells.add(cname)
                self._record_origin(cname, tuple(rid for rid, _ in chunks))
                continue

            use_counter = False
            if ctype == "tc_counter":
                use_counter = True
            elif w >= 2 and ctype in ("$dff", "$sdff"):
                d_bits = cdef["connections"]["D"]
                if self._is_q_plus_one(d_bits, q_bits):
                    use_counter = True
                else:
                    # Also match `D = mux(load_en, q + 1, load_val)` -> single TC `counter`!
                    dm = self._match_same_cell(d_bits)
                    if dm and dm[1]["type"] == "$mux":
                        if self._is_q_plus_one(dm[1]["connections"]["A"], q_bits) or \
                           self._is_q_plus_one(dm[1]["connections"]["B"], q_bits):
                            use_counter = True

            label = self._seq_label(cname, cdef, q_bits, ordinals[cname])
            if use_counter:
                nid = self.g.counter(w, label=label)
                self.seq_nodes[cname] = (nid, "counter")
            else:
                nid = self.g.register(w, label=label)
                self.seq_nodes[cname] = (nid, "register")
            self._register_output_bits(q_bits, nid)
            self.mapped_cells.add(cname)
            self._record_origin(cname, (nid,))

        wire_memories(self, memories)

        # Step 4: Wire all sequential cell inputs (which transitively maps combinational logic)
        for cname, cdef in self.seq_cells:
            with self._track_origin(cname):
                if cname in self.wide_registers:
                    self._wire_register_chunks(cname, cdef, self.wide_registers[cname])
                else:
                    self._wire_seq_cell(cname, cdef)

        # Step 5: Map all module outputs -> cc_output
        for pname, pdef in ports.items():
            if pdef["direction"] != "output":
                continue
            self._port_bundle(pname, pdef, used_labels)

        self._record_layout_metadata()
        self._record_operations()
        # Step 6: Prune dead / fused nodes & verify 0 combinational loops
        pruned = self.optimizer.run(self.g)
        pruned.validate_physical_widths()
        pruned.topo_order()
        return pruned

    def _record_layout_metadata(self):
        aliases = defaultdict(set)
        self.g.module_hints = {key: value for key, value in self.mod.get("attributes", {}).items()
                               if key in ("tc_layout", "tc_group") and isinstance(value, str)}
        for name, net in sorted(self.mod.get("netnames", {}).items()):
            if net.get("hide_name"):
                continue
            bits = net["bits"]
            for index, bit in enumerate(bits):
                if bit not in self.bit_driver:
                    continue
                node, native_bit = self.bit_driver[bit]
                hdl_index = len(bits) - 1 - index if net.get("upto") else index
                aliases[node].add((name, net.get("offset", 0) + hdl_index, native_bit))
                for key, value in net.get("attributes", {}).items():
                    if key in ("tc_group", "tc_role") and isinstance(value, str):
                        value = value.strip()
                        self.g.net_hints.setdefault(node, {}).setdefault(key, value)
                        origin = self.g.provenance.setdefault(node, {})
                        origin.setdefault("net_hints", {}).setdefault(name, {})[key] = value
        self.g.signal_bits = {node: tuple(sorted(bits)) for node, bits in aliases.items()}
        for node, bits in aliases.items():
            paths = {tuple(name.split(".")[:-1]) for name, _, _ in bits if "." in name}
            if paths:
                self.g.instance_paths[node] = min(paths, key=lambda path: (len(path), path))
        mapped = {
            name: (value if isinstance(value, int) else value.segments[0].signal)
            for name, value in self.cell_out_node.items()
        }
        mapped.update({name: node for name, (node, _) in self.seq_nodes.items()})
        hdl_paths = defaultdict(set)
        for name, node in mapped.items():
            hdlname = self.cells[name].get("attributes", {}).get("hdlname", "").split()
            if len(hdlname) > 1:
                hdl_paths[node].add(tuple(hdlname[:-1]))
        for node, paths in hdl_paths.items():
            self.g.instance_paths.setdefault(node, min(paths, key=lambda path: (len(path), path)))

    def _record_operations(self):
        members = defaultdict(list)
        for node, origin in self.g.provenance.items():
            for source in (origin, *origin.get("origins", ())):
                if cell := source.get("cell"):
                    members[cell].append(node)
        groups = {group.cell: group.kind for group in self.g.chunk_lowerings.values()}
        for name, cell in self.cells.items():
            ports = cell["connections"]
            direction = cell.get("port_directions", {})
            outputs = tuple((pin, len(bits)) for pin, bits in ports.items()
                            if direction.get(pin) == "output" or pin in {"Y", "Q", "y", "q"})
            inputs = tuple((pin, len(bits)) for pin, bits in ports.items()
                           if pin not in {port for port, _ in outputs})
            value = self.cell_out_node.get(name)
            segments = ()
            if isinstance(value, WideValue):
                segments = value.segments
            elif value is not None:
                segments = (SignalSegment(value, 0, self.g.out_width(value)),)
            elif name in self.wide_registers:
                segments = WideValue.from_signals(self.wide_registers[name]).segments
            elif name in self.seq_nodes:
                node, _ = self.seq_nodes[name]
                segments = (SignalSegment(node, 0, self.g.out_width(node)),)
            operator = cell["type"]
            strategy = groups.get(name, "native_or_folded")
            if name in self.optimizer.selects:
                strategy = self.optimizer.selects[name]
            elif name in self.g.mux_lowerings:
                strategy = "mux_tree"
            elif operator in ("$slice", "$concat", "$pos"):
                strategy = "logical_view"
            elif name not in self.mapped_cells:
                strategy = "unmaterialized"
            self.g.lowering_operations[name] = OperationLowering(
                self.module_name, name, operator, cell.get("attributes", {}).get("src"),
                inputs, outputs, strategy, tuple(members[name]),
                tuple((segment.signal, segment.offset, segment.width, segment.repeated_bit) for segment in segments),
            )

    @contextmanager
    def _track_origin(self, cname: str):
        first = len(self.g.nodes)
        enclosing = self.g._comb_reuses
        reused = self.g._comb_reuses = set()
        self._origin_stack.append(cname)
        try:
            yield
        finally:
            self._origin_stack.pop()
            self.g._comb_reuses = enclosing
        self._record_origin(cname, range(first, len(self.g.nodes)), new_nodes_only=True)
        self._record_origin(cname, sorted(reused))
        for node in set(range(first, len(self.g.nodes))) | reused:
            if node in self._lowering_annotations and node in self.g.provenance:
                self.g.provenance[node].update(self._lowering_annotations[node])

    def _record_origin(self, cname: str, nodes, *, new_nodes_only: bool = False):
        if isinstance(nodes, WideValue):
            nodes = tuple(dict.fromkeys(
                segment.signal for segment in nodes.segments
            ))
        elif isinstance(nodes, int):
            nodes = (nodes,)
        cell = self.cells[cname]
        attributes = cell.get("attributes", {})
        record = {
            "module": self.module_name, "cell": cname, "operator": cell["type"],
            "source": attributes.get("src"), "hdl_name": attributes.get("hdlname"),
            "hints": {key: attributes[key] for key in ("tc_layout", "tc_group") if key in attributes},
        }
        for node in nodes:
            if node not in self.g.provenance:
                self.g.provenance[node] = {**record, "hints": record["hints"].copy()}
            elif not new_nodes_only:
                primary = self.g.provenance[node]
                if primary["cell"] != cname:
                    origins = primary.setdefault("origins", [])
                    if all(origin["cell"] != cname for origin in origins):
                        origins.append(record)
                        for key, value in record["hints"].items():
                            primary["hints"].setdefault(key, value)

    def _wire_seq_cell(self, cname: str, cdef: dict):
        ctype = cdef["type"]
        nid, seq_kind = self.seq_nodes[cname]
        q_bits = cdef["connections"].get("Q") or cdef["connections"].get("q")
        w = len(q_bits)

        if ctype == "tc_counter":
            en = self.resolve_bits(cdef["connections"]["load_en"], 1)
            val = self.resolve_bits(cdef["connections"]["load_val"], w)
            self.g.wire_counter(nid, en, val)
            return

        params = cdef.get("parameters", {})
        d_bits = cdef["connections"]["D"]

        if seq_kind == "counter":
            # Determine overwrite_en and overwrite_val
            if self._is_q_plus_one(d_bits, q_bits):
                if ctype == "$dff":
                    self.g.wire_counter(nid, self.g.const(0, 1), self.g.const(0, w))
                elif ctype == "$sdff":
                    srst = self.resolve_bits(cdef["connections"]["SRST"], 1)
                    if _param_int(params, "SRST_POLARITY", 1) == 0:
                        srst = self.g.not1(srst)
                    sval = self.g.const(_param_int(params, "SRST_VALUE", 0), w)
                    self.g.wire_counter(nid, srst, sval)
                return

            # Matched `D = mux(sel, q + 1, load_val)` (or reversed)
            _, mux_def = self._match_same_cell(d_bits)
            sel = self.resolve_bits(mux_def["connections"]["S"], 1)
            if self._is_q_plus_one(mux_def["connections"]["A"], q_bits):
                load_en = sel
                load_val = self.resolve_bits(mux_def["connections"]["B"], w)
            else:
                load_en = self.g.not1(sel)
                load_val = self.resolve_bits(mux_def["connections"]["A"], w)

            if ctype == "$sdff":
                srst = self.resolve_bits(cdef["connections"]["SRST"], 1)
                if _param_int(params, "SRST_POLARITY", 1) == 0:
                    srst = self.g.not1(srst)
                sval = self.g.const(_param_int(params, "SRST_VALUE", 0), w)
                load_en = self.g.or1(srst, load_en)
                load_val = self.g.mux(srst, load_val, sval, bits=w)
            self.g.wire_counter(nid, load_en, load_val)
            return

        self._wire_register_chunks(cname, cdef, [(nid, w)])

    def _wire_register_chunks(self, cname, cell, chunks):
        operator = cell["type"]
        ports = cell["connections"]
        params = cell.get("parameters", {})
        data = self.resolve_value(ports["D"])

        def control(name):
            signal = self.resolve_bits(ports[name], 1)
            return signal if _param_int(params, f"{name}_POLARITY", 1) else self.g.not1(signal)

        enable = control("EN") if "EN" in ports else self.g.const(1, 1)
        reset = control("SRST") if "SRST" in ports else None
        write_enable = self.g.or1(reset, enable) if operator == "$sdffe" else enable
        reset_word = _param_int(params, "SRST_VALUE", 0)
        offset = 0
        steps = []
        for register, width in chunks:
            d_node = materialize_range(self.g, data, offset, width, cache=self._wide_materialize_cache)
            if reset is not None:
                reset_value = self.g.const((reset_word >> offset) & ((1 << width) - 1), width)
                d_node = self.g.mux(reset, d_node, reset_value, bits=width)
            self.g.wire_register(register, write_enable, d_node)
            steps.append(ChunkStep(offset, width, register, (register,), write_enable, reset))
            offset += width
        if len(chunks) > 1:
            self._record_chunks("register_bank", offset, steps)

    # ---------------- Combinational Cell Tech-Mapper ----------------
    def _map_cell(self, cname: str) -> int | WideValue:
        if cname in self.mapped_cells:
            return self.cell_out_node[cname]
        self.mapped_cells.add(cname)

        with self._track_origin(cname):
            return self._build_cell(cname)

    def _build_cell(self, cname: str) -> int | WideValue:
        cdef = self.cells[cname]
        ctype = cdef["type"]
        params = cdef.get("parameters", {})
        conns = cdef["connections"]
        y_bits = conns.get("Y") or conns.get("y")
        y_w = len(y_bits)

        a_signed = bool(_param_int(params, "A_SIGNED", 0))
        b_signed = bool(_param_int(params, "B_SIGNED", 0))

        grouped = None
        if self.field_decode and y_w == 1:
            if ctype in ("$or", "$logic_or", "$reduce_or", "$reduce_bool"):
                grouped = self._decode_union(y_bits)
            elif ctype == "$not" and len(conns["A"]) == 1:
                # Match before the NOR peephole splits the root.
                union = self._decode_union(conns["A"])
                if union is not None:
                    grouped = self.g.not1(union)
        if grouped is not None:
            out = grouped
        # --- Explicit TC Blackbox Primitives ---
        elif ctype == "tc_clz":
            a = self.resolve_bits(conns["a"], y_w)
            out = self.g.clz(a, y_w)
        elif ctype == "tc_ctz":
            a = self.resolve_bits(conns["a"], y_w)
            out = self.g.ctz(a, y_w)
        elif ctype == "tc_rol":
            a = self.resolve_bits(conns["a"], y_w)
            sh = self.resolve_bits(conns["sh"])
            out = self.g.rol(a, sh, y_w)
        elif ctype == "tc_ror":
            a = self.resolve_bits(conns["a"], y_w)
            sh = self.resolve_bits(conns["sh"])
            out = self.g.ror(a, sh, y_w)
        elif ctype == "tc_switch":
            en = self.resolve_bits(conns["en"], 1)
            a = self.resolve_bits(conns["a"], y_w)
            out = self.g.switch(en, a, y_w)
        elif ctype == "$tribuf":
            en = self.resolve_bits(conns["EN"], 1)
            a = self.resolve_bits(conns["A"], y_w)
            out = self.g.switch(en, a, y_w)

        # --- Unary Operations ---
        elif ctype == "$pos":
            value = self.resolve_value(conns["A"], y_w, signed=a_signed)
            out = (value if value.width > PHYSICAL_WORD_WIDTH else
                   materialize_range(
                       self.g, value, 0, value.width,
                       cache=self._wide_materialize_cache,
                   ))
        elif ctype == "$neg":
            a = self.resolve_bits(conns["A"], y_w, signed=a_signed)
            out = self.g.neg(a, y_w)
        elif ctype == "$not":
            if y_w > PHYSICAL_WORD_WIDTH:
                a = self.resolve_value(conns["A"], y_w, signed=a_signed)
                out = self._wide_unary_value(
                    lambda node, width: self.g.notw(node, width), a, y_w,
                )
            else:
                # Peephole fusion: ~ (a & b) -> nand, ~ (a | b) -> nor, ~ (a ^ b) -> xnor!
                inner = self._match_same_cell(conns["A"])
                fused = None
                if inner and len(conns["A"]) == y_w:
                    _, idef = inner
                    itype = idef["type"]
                    if itype in ("$and", "$or", "$xor"):
                        ip = idef.get("parameters", {})
                        ia = self.resolve_bits(idef["connections"]["A"], y_w, signed=bool(_param_int(ip, "A_SIGNED", 0)))
                        ib = self.resolve_bits(idef["connections"]["B"], y_w, signed=bool(_param_int(ip, "B_SIGNED", 0)))
                        if itype == "$and":
                            fused = self.g.nandw(ia, ib, y_w)
                        elif itype == "$or":
                            fused = self.g.norw(ia, ib, y_w)
                        elif itype == "$xor":
                            fused = self.g.xnorw(ia, ib, y_w)
                if fused is not None:
                    out = fused
                else:
                    a = self.resolve_bits(conns["A"], y_w, signed=a_signed)
                    out = self.g.notw(a, y_w)

        # --- Reduction & Logical Unary ---
        elif ctype == "$logic_not":
            aw = len(conns["A"])
            if aw > PHYSICAL_WORD_WIDTH:
                res = self.g.not1(self._wide_nonzero(
                    self.resolve_value(conns["A"], aw),
                ))
            else:
                a = self.resolve_bits(conns["A"], aw)
                res = self.g.not1(a) if aw == 1 else self.g.eq(a, self.g.const(0, aw), aw)
            out = self._resize(res, 1, y_w, signed=False)
        elif ctype in ("$reduce_or", "$reduce_bool"):
            aw = len(conns["A"])
            if aw > PHYSICAL_WORD_WIDTH:
                res = self._wide_nonzero(self.resolve_value(conns["A"], aw))
            else:
                a = self.resolve_bits(conns["A"], aw)
                res = a if aw == 1 else self.g.not1(self.g.eq(a, self.g.const(0, aw), aw))
            out = self._resize(res, 1, y_w, signed=False)
        elif ctype == "$reduce_and":
            aw = len(conns["A"])
            if aw > PHYSICAL_WORD_WIDTH:
                res = self._wide_all_ones(self.resolve_value(conns["A"], aw))
            else:
                a = self.resolve_bits(conns["A"], aw)
                res = a if aw == 1 else self.g.eq(a, self.g.const((1 << aw) - 1, aw), aw)
            out = self._resize(res, 1, y_w, signed=False)
        elif ctype in ("$reduce_xor", "$reduce_xnor"):
            aw = len(conns["A"])
            if aw > PHYSICAL_WORD_WIDTH:
                res = self._wide_parity(self.resolve_value(conns["A"], aw))
            else:
                a = self.resolve_bits(conns["A"], aw)
                bits_1 = [self.g.slice(a, i, 1) for i in range(aw)]
                while len(bits_1) > 1:
                    nxt = []
                    for i in range(0, len(bits_1), 2):
                        if i + 1 < len(bits_1):
                            nxt.append(self.g.xor1(bits_1[i], bits_1[i + 1]))
                        else:
                            nxt.append(bits_1[i])
                    bits_1 = nxt
                res = bits_1[0]
            if ctype == "$reduce_xnor":
                res = self.g.not1(res)
            out = self._resize(res, 1, y_w, signed=False)

        # --- Arithmetic ---
        elif ctype in ("$add", "$sub") and not TARGET.supports_component("add", {"width": y_w}):
            signed = a_signed and b_signed
            a = self.resolve_value(conns["A"], y_w, signed=signed)
            b = self.resolve_value(conns["B"], y_w, signed=signed)
            out = self._wide_arithmetic(ctype, a, b)
        elif ctype == "$add":
            signed = a_signed and b_signed
            ok_a, va = _is_const_bits(conns["A"])
            ok_b, vb = _is_const_bits(conns["B"])
            if ok_b and vb == 1 and (not signed or len(conns["B"]) > 1):
                a = self.resolve_bits(conns["A"], y_w, signed=signed)
                out = self.g.inc(a, y_w)
            elif ok_a and va == 1 and (not signed or len(conns["A"]) > 1):
                b = self.resolve_bits(conns["B"], y_w, signed=signed)
                out = self.g.inc(b, y_w)
            else:
                a = self.resolve_bits(conns["A"], y_w, signed=signed)
                b = self.resolve_bits(conns["B"], y_w, signed=signed)
                out = self.g.add(a, b, y_w)
        elif ctype == "$sub":
            signed = a_signed and b_signed
            a = self.resolve_bits(conns["A"], y_w, signed=signed)
            b = self.resolve_bits(conns["B"], y_w, signed=signed)
            out = self.g.sub(a, b, y_w)
        elif ctype == "$mul":
            if not TARGET.supports_component("mul", {"width": y_w}):
                a = self.resolve_value(conns["A"], y_w, signed=a_signed)
                b = self.resolve_value(conns["B"], y_w, signed=b_signed)
                out = self._wide_multiply(a, b)
            else:
                a = self.resolve_bits(conns["A"], y_w, signed=a_signed)
                b = self.resolve_bits(conns["B"], y_w, signed=b_signed)
                out = self.g.mul(a, b, y_w)
        elif ctype in ("$div", "$mod"):
            out = self._map_divmod(
                conns["A"], conns["B"], y_w, signed=a_signed and b_signed, quotient=ctype == "$div",
            )

        # --- Bitwise (with Rotate Idiom Detection on $or!) ---
        elif ctype == "$and":
            if y_w > PHYSICAL_WORD_WIDTH:
                a = self.resolve_value(conns["A"], y_w, signed=a_signed)
                b = self.resolve_value(conns["B"], y_w, signed=b_signed)
                out = self._wide_binary_value(
                    lambda x, y, width: self.g.andw(x, y, width), a, b, y_w,
                )
            else:
                a = self.resolve_bits(conns["A"], y_w, signed=a_signed)
                b = self.resolve_bits(conns["B"], y_w, signed=b_signed)
                out = self.g.andw(a, b, y_w)
        elif ctype == "$or":
            if y_w > PHYSICAL_WORD_WIDTH:
                a = self.resolve_value(conns["A"], y_w, signed=a_signed)
                b = self.resolve_value(conns["B"], y_w, signed=b_signed)
                out = self._wide_binary_value(
                    lambda x, y, width: self.g.orw(x, y, width), a, b, y_w,
                )
            else:
                a = self.resolve_bits(conns["A"], y_w, signed=a_signed)
                b = self.resolve_bits(conns["B"], y_w, signed=b_signed)
                out = self.g.orw(a, b, y_w)
        elif ctype == "$xor":
            if y_w > PHYSICAL_WORD_WIDTH:
                a = self.resolve_value(conns["A"], y_w, signed=a_signed)
                b = self.resolve_value(conns["B"], y_w, signed=b_signed)
                out = self._wide_binary_value(
                    lambda x, y, width: self.g.xorw(x, y, width), a, b, y_w,
                )
            else:
                a = self.resolve_bits(conns["A"], y_w, signed=a_signed)
                b = self.resolve_bits(conns["B"], y_w, signed=b_signed)
                out = self.g.xorw(a, b, y_w)
        elif ctype == "$xnor":
            if y_w > PHYSICAL_WORD_WIDTH:
                a = self.resolve_value(conns["A"], y_w, signed=a_signed)
                b = self.resolve_value(conns["B"], y_w, signed=b_signed)
                out = self._wide_binary_value(
                    lambda x, y, width: self.g.xnorw(x, y, width), a, b, y_w,
                )
            else:
                a = self.resolve_bits(conns["A"], y_w, signed=a_signed)
                b = self.resolve_bits(conns["B"], y_w, signed=b_signed)
                out = self.g.xnorw(a, b, y_w)

        # --- Logical Binary ---
        elif ctype in ("$logic_and", "$logic_or"):
            aw, bw = len(conns["A"]), len(conns["B"])
            a = self.resolve_bits(conns["A"], aw)
            b = self.resolve_bits(conns["B"], bw)
            ba = a if aw == 1 else self.g.not1(self.g.eq(a, self.g.const(0, aw), aw))
            bb = b if bw == 1 else self.g.not1(self.g.eq(b, self.g.const(0, bw), bw))
            res = self.g.and1(ba, bb) if ctype == "$logic_and" else self.g.or1(ba, bb)
            out = self._resize(res, 1, y_w, signed=False)

        # --- Explicit word packing and selection ---
        elif ctype == "$concat":
            low = self.resolve_value(conns["B"])
            high = self.resolve_value(conns["A"])
            out = low.concatenate(high)
        elif ctype == "$slice":
            source = self.resolve_value(conns["A"])
            offset = _param_int(params, "OFFSET", 0)
            out = source.slice(offset, y_w)
        elif ctype == "$bmux":
            out = self._lower_bmux(cname, conns, params, y_w)

        # --- Shifts ---
        elif ctype in ("$shl", "$sshl", "$shr", "$sshr") and not TARGET.supports_custom_port(
            max(len(conns["A"]), len(conns["B"]), y_w)
        ):
            out = self._wide_shift(ctype, conns, y_w, a_signed, b_signed)
        elif ctype in ("$shl", "$sshl"):
            op_w = max(len(conns["A"]), y_w)
            a = self.resolve_bits(conns["A"], op_w, signed=a_signed)
            b = self.resolve_bits(conns["B"])
            res = self.g.lsl(a, b, op_w)
            out = self._resize(res, op_w, y_w, signed=False)
        elif ctype == "$shr":
            op_w = max(len(conns["A"]), y_w)
            a = self.resolve_bits(conns["A"], op_w, signed=a_signed)
            b = self.resolve_bits(conns["B"])
            res = self.g.lsr(a, b, op_w)
            out = self._resize(res, op_w, y_w, signed=False)
        elif ctype == "$sshr":
            op_w = max(len(conns["A"]), y_w)
            a = self.resolve_bits(conns["A"], op_w, signed=a_signed)
            b = self.resolve_bits(conns["B"])
            res = self.g.asr(a, b, op_w) if a_signed else self.g.lsr(a, b, op_w)
            out = self._resize(res, op_w, y_w, signed=a_signed)
        elif ctype in ("$shift", "$shiftx"):
            lowered = self.optimizer.lower_select(self, cname, ctype, conns, y_w, b_signed)
            if lowered is None:
                lowered = self._try_lower_aligned_word_select(
                    cname, ctype, conns, params, y_w,
                )
            if lowered is None:
                lowered = self._try_lower_dynamic_window(
                    cname, ctype, conns, params, y_w,
                )
            if lowered is not None:
                out = lowered
            elif not TARGET.supports_custom_port(max(len(conns["A"]), len(conns["B"]), y_w)):
                out = self._wide_shift(ctype, conns, y_w, a_signed, b_signed)
            else:
                # Yosys $shift: if B_SIGNED and B < 0 -> shift left by -B,
                # otherwise shift right by B.
                op_w = max(len(conns["A"]), y_w)
                a = self.resolve_bits(conns["A"], op_w, signed=a_signed and ctype != "$shiftx")
                bw = len(conns["B"])
                b = self.resolve_bits(conns["B"], bw)
                if b_signed:
                    sb = self.g.slice(b, bw - 1, 1)
                    nb = self.g.neg(b, bw)
                    r_sh = self.g.lsr(a, b, op_w)
                    l_sh = self.g.lsl(a, nb, op_w)
                    res = self.g.mux(sb, r_sh, l_sh, bits=op_w)
                else:
                    res = self.g.lsr(a, b, op_w)
                out = self._resize(res, op_w, y_w, signed=False)

        # --- Comparisons ---
        elif ctype in ("$eq", "$eqx", "$ne", "$nex"):
            op_w = max(len(conns["A"]), len(conns["B"]))
            sgn = a_signed and b_signed
            eq1 = None
            if self.field_decode:
                eq1 = self._decode_constant(conns["A"], conns["B"], op_w, sgn)
            if eq1 is None and op_w > PHYSICAL_WORD_WIDTH:
                eq1 = self._wide_equal(
                    self.resolve_value(conns["A"], op_w, signed=sgn),
                    self.resolve_value(conns["B"], op_w, signed=sgn),
                )
            elif eq1 is None:
                a = self.resolve_bits(conns["A"], op_w, signed=sgn)
                b = self.resolve_bits(conns["B"], op_w, signed=sgn)
                eq1 = self.g.eq(a, b, op_w)
            res = eq1 if ctype in ("$eq", "$eqx") else self.g.not1(eq1)
            out = self._resize(res, 1, y_w, signed=False)
        elif ctype in ("$lt", "$gt", "$le", "$ge"):
            op_w = max(len(conns["A"]), len(conns["B"]))
            sgn = a_signed and b_signed
            if op_w > PHYSICAL_WORD_WIDTH:
                a = self.resolve_value(conns["A"], op_w, signed=sgn)
                b = self.resolve_value(conns["B"], op_w, signed=sgn)
                lt_fn = lambda x, y: self._wide_less(x, y, sgn)
            else:
                a = self.resolve_bits(conns["A"], op_w, signed=sgn)
                b = self.resolve_bits(conns["B"], op_w, signed=sgn)
                base_lt = self.g.lts if sgn else self.g.ltu
                lt_fn = lambda x, y: base_lt(x, y, op_w)
            if ctype == "$lt":
                res = lt_fn(a, b)
            elif ctype == "$gt":
                res = lt_fn(b, a)
            elif ctype == "$le":
                res = self.g.not1(lt_fn(b, a))
            else:  # $ge
                res = self.g.not1(lt_fn(a, b))
            out = self._resize(res, 1, y_w, signed=False)

        # --- Multiplexers ($mux, $pmux) ---
        elif ctype == "$mux":
            s = self.resolve_bits(conns["S"], 1)
            if y_w > PHYSICAL_WORD_WIDTH:
                a = self.resolve_value(conns["A"], y_w)
                b = self.resolve_value(conns["B"], y_w)
                out = self._wide_mux_value(s, a, b, y_w)
            else:
                a = self.resolve_bits(conns["A"], y_w)
                b = self.resolve_bits(conns["B"], y_w)
                out = self.g.mux(s, a, b, bits=y_w)
        elif ctype == "$pmux":
            # Priority/one-hot mux: S has K bits; B has K*y_w bits; default is A
            s_bits = conns["S"]
            b_bits = conns["B"]
            current_is_wide = y_w > PHYSICAL_WORD_WIDTH
            cur = (self.resolve_value(conns["A"], y_w)
                   if current_is_wide else self.resolve_bits(conns["A"], y_w))
            k = len(s_bits)
            for idx in range(k):
                si = self.resolve_bits([s_bits[idx]], 1)
                branch_bits = b_bits[idx * y_w : (idx + 1) * y_w]
                if current_is_wide:
                    bi = self.resolve_value(branch_bits, y_w)
                    cur = self._wide_mux_value(si, cur, bi, y_w)
                else:
                    bi = self.resolve_bits(branch_bits, y_w)
                    cur = self.g.mux(si, cur, bi, bits=y_w)
            out = cur

        else:
            raise NotImplementedError(f"Unsupported Yosys cell type '{ctype}' in cell '{cname}'")

        self.cell_out_node[cname] = out
        self._record_origin(cname, out)
        self._register_output_bits(y_bits, out)
        return out


def map_yosys_to_tc(
    yosys_json: dict,
    top_module: str,
    *, opt_level: int | str = 2, field_decode: bool = False, sync_read_overrides=None,
) -> tuple[TCNetlist, set[str]]:
    """Convert Yosys JSON top module into a pruned, loop-free TCNetlist + set of stripped clock ports."""
    mod_def = yosys_json["modules"][top_module]
    mapper = YosysToTCMapper(top_module, mod_def, opt_level=opt_level,
                             field_decode=field_decode, sync_read_overrides=sync_read_overrides)
    tc_netlist = mapper.map_module()
    return tc_netlist, mapper.clock_port_names
