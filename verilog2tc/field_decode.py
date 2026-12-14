"""Choose shared bit-fields that are plausible field-dispatch candidates.

The choice is only a lowering hint. Field dispatch runs later, after LLVM O2,
and rechecks the real SSA graph and clone budget. Keeping the estimate here
avoids manufacturing wide switches for unrelated comparisons or sparse fields.
"""

from collections import defaultdict


MAX_KEY_BITS = 16
MAX_COPIES = 128
MIN_CONTROLS = 3
# When replacing a viable selector, require the projected keys to fit
# even at the FDP region limit. O2 can still alter the real key set.
MAX_COMPOSED_CASES = 98304 // (2048 + 2)


def _dispatch_cases(width, observed):
    """Cases planned by FDP for an unpadded, compact bit-field."""
    # FDP enumerates every key for a dense domain of at most six bits. A
    # composed field wider than that uses only the observed comparison keys.
    return 1 << width if width <= 6 else observed


def _score(width, controls, observed):
    if width < 2 or width > MAX_KEY_BITS or controls < MIN_CONTROLS:
        return 0
    cases = _dispatch_cases(width, observed)
    if cases < 2 or cases > MAX_COPIES:
        return 0
    # Sparse enumeration clones many cases that can never be selected. It
    # receives a high FDP score, but is not useful decoder specialization.
    if width <= 6 and observed * 2 < cases:
        return 0
    return (controls + 1) * cases


class FieldPlanner:
    """Plan shared keys from comparisons visible before LLVM optimization."""

    def __init__(self, cells):
        comparisons = set()
        for cell in cells:
            if cell["type"] not in ("$eq", "$eqx", "$ne", "$nex"):
                continue
            ports = cell["connections"]
            a = ports.get("A")
            b = ports.get("B")
            if not a or not b or len(a) != len(b) or not 2 <= len(a) <= 64:
                continue
            if all(isinstance(bit, int) for bit in a) and all(bit in ("0", "1") for bit in b):
                source = a
                literal = b
            elif all(isinstance(bit, int) for bit in b) and all(bit in ("0", "1") for bit in a):
                source = b
                literal = a
            else:
                continue
            comparisons.add((tuple(source), int("".join(reversed(literal)), 2)))

        self.comparisons = tuple(comparisons)
        self.direct_fields = {bits for bits, _ in comparisons}
        by_bit = defaultdict(list)
        for index, (bits, _) in enumerate(self.comparisons):
            for bit in bits:
                by_bit[bit].append(index)
        self.by_bit = {bit: tuple(indices) for bit, indices in by_bit.items()}
        self._scores = {}
        self._projected_scores = {}
        self.plans = {}

    def _candidate_comparisons(self, field):
        indices = set()
        for bit in field:
            indices.update(self.by_bit.get(bit, ()))
        return (self.comparisons[index] for index in sorted(indices))

    def _field_score(self, field):
        """Estimate FDP's ``(controls + 1) * cases`` for one compact field."""
        if field in self._scores:
            return self._scores[field]
        width = len(field)
        if width < 2 or width > MAX_KEY_BITS or len(set(field)) != width:
            self._scores[field] = 0
            return 0

        positions = {bit: index for index, bit in enumerate(field)}
        controls = 0
        keys = set()
        for compared, literal in self._candidate_comparisons(field):
            indices = []
            for bit in compared:
                position = positions.get(bit)
                if position is None or (indices and position <= indices[-1]):
                    break
                indices.append(position)
            else:
                # A field mask can omit bits, but extraction must preserve their
                # order in the compact value. FDP only expands patterns that
                # leave at most two bits unconstrained.
                controls += 1
                missing = width - len(indices)
                if missing > 2:
                    continue
                mask = 0
                value = 0
                for source_index, field_index in enumerate(indices):
                    mask |= 1 << field_index
                    value |= ((literal >> source_index) & 1) << field_index
                free = [index for index in range(width) if not mask & (1 << index)]
                for combination in range(1 << len(free)):
                    key = value
                    for option, field_index in enumerate(free):
                        key |= ((combination >> option) & 1) << field_index
                    keys.add(key)
                    if len(keys) > MAX_COPIES:
                        break
                if len(keys) > MAX_COPIES:
                    break

        score = _score(width, controls, len(keys))
        self._scores[field] = score
        return score

    def _projected_score(self, field):
        """Estimate a selector's value when comparisons include more bits."""
        if field in self._projected_scores:
            return self._projected_scores[field]
        width = len(field)
        if width < 3 or width > MAX_KEY_BITS or len(set(field)) != width:
            self._projected_scores[field] = 0
            return 0
        values = set()
        for compared, literal in self._candidate_comparisons(field):
            if len(compared) < width:
                continue
            # Only a contiguous subsequence of a wider comparison can be
            # repacked by plan_ranges. Yosys bit order is least significant first.
            for start in range(len(compared) - width + 1):
                if compared[start:start + width] == field:
                    values.add((literal >> start) & ((1 << width) - 1))
        # Reused tests coalesce in TC-IR. Count each projected literal once.
        score = _score(width, len(values), len(values))
        self._projected_scores[field] = score
        return score

    def plan_ranges(self, bits, widths):
        """Return non-overlapping ``(start, count)`` term groups worth packing.

        A range of terms is packed as one compact key. Choosing by the same
        controls/case product as FDP lets a dense inner selector remain
        independent while fragmented neighbouring keys are rebuilt.
        """
        key = (tuple(bits), tuple(widths))
        if key in self.plans:
            return self.plans[key]
        if any(width <= 0 for width in widths) or sum(widths) != len(bits):
            self.plans[key] = ()
            return ()

        offsets = [0]
        for width in widths:
            offsets.append(offsets[-1] + width)
        candidates = []
        protected = {}
        for start in range(len(widths)):
            for end in range(start + 1, len(widths) + 1):
                width = offsets[end] - offsets[start]
                if width > MAX_KEY_BITS:
                    break
                field = tuple(bits[offsets[start]:offsets[end]])
                score = self._field_score(field)
                # Infer a key only for an entire run of tiny fragments.
                # Projecting every subrange would reward arbitrary slices
                # because FDP enumerates all cases for short fields.
                if (end > start + 1 and max(widths[start:end]) <= 2
                        and (start == 0 or widths[start - 1] > 2)
                        and (end == len(widths) or widths[end] > 2)):
                    score = max(score, self._projected_score(field))
                # Reuse the same composed key for direct comparisons and OR trees.
                composed = width > 8 and field in self.direct_fields and end > start + 1
                if composed:
                    score = self._projected_score(field)
                    if score > _score(width, MAX_COMPOSED_CASES, MAX_COMPOSED_CASES):
                        continue
                if score and end > start + 1:
                    candidates.append((-score, width, start, end, composed))
                if width >= 3 and end == start + 1:
                    protected[start] = max(score, self._projected_score(field))

        chosen = []
        occupied = set()
        for negative_score, _, start, end, composed in sorted(candidates):
            # A combined field must beat each independent selector. Keep
            # individual fields on ties and for speculative fragments.
            standalone = max(protected.get(i, 0) for i in range(start, end))
            if standalone and (not composed or -negative_score <= standalone):
                continue
            terms = range(start, end)
            if any(index in occupied for index in terms):
                continue
            occupied.update(terms)
            chosen.append((start, end - start))
        plan = tuple(sorted(chosen))
        self.plans[key] = plan
        return plan


def control_enable_lookup(ports, drivers):
    """Find a flag whose absence implies that a control or table index is zero.

    A flag must be an exact OR of comparison results (optionally inverted).
    For encoded outputs an upper bound suffices: every set bit must come
    from one of those hits. Unknown drivers and ambiguous widths opt out.
    """
    cache = {}

    def hits(bit, encoded, depth):
        if depth > 192:
            return None
        if bit == "0":
            return frozenset()
        key = (bit, encoded)
        if key in cache:
            return cache[key]
        if bit not in drivers:
            return None
        cache[key] = None
        _, cell = drivers[bit]
        kind, c = cell["type"], cell["connections"]
        y = c.get("Y", [])
        if bit not in y:
            return None
        if kind in ("$eq", "$eqx") and len(y) == 1:
            if any(all(b in ("0", "1") for b in c[k]) for k in ("A", "B")):
                cache[key] = frozenset((bit,))
        elif kind == "$or" and len(c["A"]) == len(c["B"]) == len(y):
            i = y.index(bit)
            cache[key] = union((c["A"][i], c["B"][i]), encoded, depth + 1)
        elif kind in ("$reduce_or", "$reduce_bool") and len(y) == 1:
            cache[key] = union(c["A"], encoded, depth + 1)
        elif encoded and kind == "$mux" and len(c["S"]) == 1 and len(c["A"]) == len(y):
            if c["A"][y.index(bit)] == "0":
                cache[key] = hits(c["S"][0], True, depth + 1)
        return cache[key]

    def union(bits, encoded, depth=0):
        result = set()
        for bit in bits:
            found = hits(bit, encoded, depth)
            if found is None:
                return None
            result.update(found)
        return frozenset(result)

    outputs = [p["bits"] for p in ports.values() if p["direction"] == "output"]
    flags = []
    for bits in outputs:
        if len(bits) != 1 or bits[0] not in drivers:
            continue
        bit = bits[0]
        _, cell = drivers[bit]
        invert = cell["type"] in ("$not", "$logic_not")
        if invert:
            inputs = cell["connections"]["A"]
            if len(inputs) != 1 or cell["connections"].get("Y") != bits:
                continue
            bit = inputs[0]
        covered = hits(bit, False, 0)
        if covered and len(covered) >= 8:
            flags.append((covered, bits[0], invert))

    flags.sort(key=lambda f: -len(f[0]))

    def lookup(bits, *, available=None):
        if flags and 2 <= len(bits) <= 8:
            used = union(bits, True)
            if used:
                for covered, flag, invert in flags:
                    if not used < covered:
                        continue
                    if available is not None and flag not in available:
                        # The flag may be a later output. Resolve it now only
                        # if every comparison operand is already available.
                        if any(isinstance(bit, int) and bit not in available
                               for hit in covered
                               for port in ("A", "B")
                               for bit in drivers[hit][1]["connections"][port]):
                            continue
                    return flag, invert
        return None

    return lookup
