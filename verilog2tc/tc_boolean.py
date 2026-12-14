"""Small truth-table cuts and control simplification for the TC gate library."""
from collections import defaultdict
from functools import lru_cache
from itertools import combinations
from operator import and_, or_, xor

from .tc_control import comparison


_BINARY = {"and_bit": and_, "or_bit": or_, "xor_bit": xor,
           "nand_bit": lambda a, b: ~(a & b), "nor_bit": lambda a, b: ~(a | b),
           "xnor_bit": lambda a, b: ~(a ^ b)}
_TERNARY = {"and_3_bit": lambda a, b, c: a & b & c,
            "or_3_bit": lambda a, b, c: a | b | c}
_GATES = {**_BINARY, **_TERNARY, "not_bit": lambda a: ~a}
_INVERSE = {"and": "nand", "or": "nor", "xor": "xnor",
            "nand": "and", "nor": "or", "xnor": "xor"}


@lru_cache(maxsize=7)
def _library(size):
    """Bit j evaluates input assignment j. A six-input table fits in 64 bits."""
    rows = 1 << size
    mask = (1 << rows) - 1
    inputs = tuple(sum(1 << j for j in range(rows) if j & (1 << i)) for i in range(size))
    # Expressions are input indices or (gate, operands). Prefer fewer gates.
    forms = {value: i for i, value in enumerate(inputs)}
    for kind, degree in (("not_bit", 1), *[(k, 2) for k in _BINARY], *[(k, 3) for k in _TERNARY]):
        for indices in combinations(range(size), degree):
            value = _GATES[kind](*(inputs[j] for j in indices)) & mask
            forms.setdefault(value, (kind, indices))
    for value, expr in list(forms.items()):
        if isinstance(expr, int):
            continue
        for i, other in enumerate(inputs):
            for kind, fn in _BINARY.items():
                forms.setdefault(fn(value, other) & mask, (kind, (expr, i)))
    return mask, inputs, forms


class BooleanPass:
    def __init__(self, g, pure, grouped, uses, counts):
        self.g, self.uses, self.counts = g, uses, counts
        self.free = pure - grouped
        self.equal = {}
        self.slices = {}
        self.added_uses = set()
        self.in_or = set()
        for i in sorted(self.free):
            n = g.nodes[i]
            if n["kind"] == "static_indexer" and n["bits"] == 1:
                self.slices[n["inputs"][0], n["settings"][0]] = i
            if test := comparison(g, i):
                self.equal[test] = i
            if n["kind"] == "or_word":
                self.in_or.update(x for x in n["inputs"] if uses[x] == 1)

    def _truth(self, i, aliases):
        g = self.g
        # Expand only private gates. Shared logic is a cut input.
        leaves, gates = set(), set()
        stack = [i]
        while stack:
            x = stack.pop()
            n = g.nodes[x]
            if x in self.free and (x == i or self.uses[x] == 1) and n["kind"] in _GATES:
                gates.add(x)
                if len(gates) > 24:
                    return None
                stack.extend(n["inputs"])
            elif n["kind"].startswith("switch_") or g.out_width(x) != 1:
                return None
            elif g._const_value(x) is None:
                leaves.add(x)
                if len(leaves) > 6:
                    return None
        if len(gates) < 2:
            return None
        mask, inputs, forms = _library(len(leaves))
        ids = sorted(leaves)
        values = dict(zip(ids, inputs))

        def evaluate(x):
            if x in values:
                return values[x]
            if x not in gates:
                return mask if g._const_value(x) else 0
            n = g.nodes[x]
            values[x] = _GATES[n["kind"]](*(evaluate(a) for a in n["inputs"])) & mask
            return values[x]

        table = evaluate(i)
        if table in (0, mask):
            return g.const(int(bool(table)), 1)
        # Reuse a subfunction even if it has more than two gates.
        for x, value in values.items():
            if x != i and value == table:
                return aliases.get(x, x)
        expr = forms.get(table)
        if expr is None or len(gates) <= 1 + int(isinstance(expr[1][0], tuple)):
            return None

        def build(term):
            if isinstance(term, int):
                return aliases.get(ids[term], ids[term])
            kind, children = term
            return g._comb(kind, 1, [build(child) for child in children])
        return build(expr)

    def _complement(self, i):
        # Only enumerate small domains. A repeated shared OR must not turn
        # into a larger network than the private nodes it replaces.
        g = self.g
        stack, seen, literals = [i], set(), set()
        source = None
        private = 0
        while stack:
            x = stack.pop()
            if x in seen:
                continue
            seen.add(x)
            if len(seen) > 128:
                return None
            n = g.nodes[x]
            if x in self.free and n["kind"] in ("or_bit", "or_3_bit"):
                private += int(i == x or self.uses[x] == 1)
                stack.extend(n["inputs"])
                continue
            test = comparison(g, x)
            if not test or (source is not None and source != test[0]):
                return None
            source = test[0]
            literals.add(test[1])
        if source is None or g.out_width(source) > 6:
            return None
        size = 1 << g.out_width(source)
        if len(literals) <= size // 2:
            return None
        missing = sorted(set(range(size)) - literals)
        if not missing:
            return g.const(1, 1)
        extra = sum((source, k) not in self.equal for k in missing)
        if 2 * extra + max(1, len(missing)-1) >= private:
            return None
        tests = []
        bits = g.out_width(source)
        for k in missing:
            x = self.equal.get((source, k))
            if x is not None:
                self.added_uses.add(x)
            tests.append(x if x is not None else g.eq(source, g.const(k, bits), bits))
        while len(tests) > 2:
            tests = [g.or1(a, b) for a, b in zip(tests[::2], tests[1::2])] + (
                tests[-1:] if len(tests) % 2 else [])
        return g.not1(tests[0]) if len(tests) == 1 else g.nor1(*tests)

    def _partition_mux(self, args, bits):
        """Partition a full choice chain on an already available address bit."""
        g = self.g
        sel, tail, arm = args
        test = comparison(g, sel)
        if not test:
            return None
        src, code = test
        width = g.out_width(src)
        if not 2 <= width <= 6:
            return None
        total = 1 << width
        base, offset = src, 0
        if g.nodes[src]["kind"] == "static_indexer":
            base, offset = g.nodes[src]["inputs"][0], g.nodes[src]["settings"][0]
        split = next((j for j in reversed(range(width)) if (base, offset+j) in self.slices), None)
        if split is None:
            return None
        entries = [(code, sel, arm)]
        seen = {code}
        while len(entries) < total - 1:
            node = g.nodes[tail]
            if (tail not in self.free or self.uses[tail] != 1 or node["kind"] != "mux_word"
                    or node["bits"] != bits):
                return None
            sel, tail, arm = node["inputs"]
            test = comparison(g, sel)
            if not test or test[0] != src or test[1] in seen:
                return None
            entries.append((test[1], sel, arm))
            seen.add(test[1])
        # Each half needs one default. Only one contains the original fallback.
        missing, = set(range(total)) - seen
        # Keep shared comparator networks intact unless one now-private
        # comparison can actually be removed from the opposite half.
        if not any(((k ^ missing) >> split) & 1 and self.uses[key] == 1 and key not in self.added_uses
                   for k, key, _ in entries):
            return None
        halves = []
        for side in (0, 1):
            choices = [(key, val) for k, key, val in entries if (k >> split) & 1 == side]
            if (missing >> split) & 1 == side:
                result = tail
            else:
                drop = min(range(len(choices)), key=lambda j: self.uses[choices[j][0]] + int(choices[j][0] in self.added_uses))
                _, result = choices.pop(drop)
            for key, val in reversed(choices):
                result = g.mux(key, result, val, bits)
            halves.append(result)
        self.counts["mux_partition"] += 1
        return g.mux(self.slices[base, offset+split], *halves, bits)

    def _mux(self, args, bits):
        g = self.g
        sel, a, b = args
        # Specialize child conditions along each incoming path. Never change
        # the child itself: another consumer may still need both branches.
        def condition(x):
            n = g.nodes[x]
            return (n["inputs"][0], True) if n["kind"] == "not_bit" else (x, False)

        key, inv = condition(sel)
        test = comparison(g, key)
        arms = [a, b]
        for branch, src in enumerate(arms):
            active = branch ^ inv
            while src in self.free and g.nodes[src]["kind"] == "mux_word":
                child, lo, hi = g.nodes[src]["inputs"]
                other, flip = condition(child)
                alt = comparison(g, other)
                if key == other:
                    value = active
                elif active and test and alt and test[0] == alt[0]:
                    value = int(test[1] == alt[1])
                else:
                    break
                src = (lo, hi)[value ^ flip]
            arms[branch] = src
        if arms != [a, b]:
            self.counts["mux_path"] += 1
            return g.mux(sel, *arms, bits)
        partition = self._partition_mux(args, bits)
        if partition is not None:
            return partition
        # Two private selectors choosing a common fallback can use one word MUX.
        for branch, src in enumerate((a, b)):
            n = g.nodes[src]
            if src not in self.free or self.uses[src] != 1 or n["kind"] != "mux_word":
                continue
            child, lo, hi = n["inputs"]
            if branch and a == lo:
                gate, x, y = g.and1(sel, child), a, hi
            elif not branch and b == hi:
                gate, x, y = g.or1(sel, child), lo, b
            else:
                continue
            self.counts["mux_shared_arm"] += 1
            return g.mux(gate, x, y, bits)
        return None

    def _encode(self, i, aliases):
        """Transpose an OR of zero-padded flags and literal MUX arms into bit equations."""
        g = self.g
        width = g.out_width(i)
        if width > 8 or i in self.in_or:
            return None
        columns = [set() for _ in range(width)]
        stack = [(i, 0)]
        removed = 0
        while stack:
            x, offset = stack.pop()
            n = g.nodes[x]
            if g._const_value(x) == 0:
                continue
            if n["kind"].startswith("switch_"):
                return None
            if g.out_width(x) == 1:
                columns[offset].add(aliases.get(x, x))
                continue
            if x not in self.free:
                return None
            private = i == x or self.uses[x] == 1
            removed += int(private)
            if n["kind"] == "mux_word":
                sel, lo, hi = n["inputs"]
                value = g._const_value(hi)
                if (g._const_value(lo) != 0 or value is None
                        or g.nodes[sel]["kind"].startswith("switch_")):
                    return None
                for bit in range(n["bits"]):
                    if value >> bit & 1:
                        columns[offset + bit].add(aliases.get(sel, sel))
            elif private and n["kind"] == "concatenator_2":
                lo, hi = n["inputs"]
                stack.extend(((lo, offset), (hi, offset + g.out_width(lo))))
            elif private and n["kind"] == "or_word":
                stack.extend((a, offset) for a in n["inputs"])
            else:
                return None
        cost = width - 1 + sum(len(col)//2 for col in columns) + int(any(not c for c in columns))
        if cost >= removed:
            return None

        def reduce_column(col):
            if not col:
                return g.const(0, 1)
            level = sorted(col)
            while len(level) > 1:
                stop = len(level) - len(level) % 3
                nxt = [g.or3(*level[j:j+3]) for j in range(0, stop, 3)]
                rest = level[stop:]
                level = nxt + ([g.or1(*rest)] if len(rest) == 2 else rest)
            return level[0]
        return g.concat_many([reduce_column(col) for col in columns])

    def rewrite(self, i, args, aliases):
        g = self.g
        n = g.nodes[i]
        k = n["kind"]
        if k == "mux_word":
            return self._mux(args, n["bits"])
        if k == "or_word":
            out = self._encode(i, aliases)
            if out is not None:
                self.counts["encode_flags"] += 1
                return out
        if k in ("not_bit", "not_word"):
            src = g.nodes[args[0]]
            op, _, suffix = src["kind"].partition("_")
            if (op in _INVERSE and suffix in ("word", "bit") and args[0] in self.free
                    and self.uses[args[0]] == 1 and src["bits"] == n["bits"]):
                self.counts["fuse_invert"] += 1
                return g._comb(_INVERSE[op] + "_" + suffix, n["bits"], src["inputs"])
        if k in ("or_bit", "or_3_bit"):
            out = self._complement(i)
            if out is not None:
                self.counts["compare_complement"] += 1
                return out
        if k in _GATES:
            out = self._truth(i, aliases)
            if out is not None:
                self.counts["truth_table"] += 1
                return out
        return None
