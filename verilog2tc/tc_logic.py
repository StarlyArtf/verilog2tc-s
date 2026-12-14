"""Word-level known bits and associative logic optimization for TC-IR."""
from collections import Counter, defaultdict
from heapq import heapify, heappop, heappush

from .tc_control import compare_sets
from .tc_primitives import live_inputs


def logic_depth(graph):
    """Longest combinational path, counting each gate once; ports and state start at zero."""
    depths = {}
    for i in graph.topo_order():
        node = graph.nodes[i]
        sources = live_inputs(node)
        depth = max((depths[src] for src in sources), default=-1)
        depths[i] = depth if node["kind"] == "cc_output" else depth + 1
    return max(depths.values(), default=0)


def known_bits(g, order):
    """Each pair contains masks of definitely zero and definitely one bits."""
    facts = {}
    for i in order:
        n = g.nodes[i]
        k, args = n["kind"], n["inputs"]
        mask = (1 << n["out_bits"]) - 1
        val = g._const_value(i)
        zero = one = 0
        if val is not None:
            zero, one = ~val, val
        elif k == "static_indexer":
            start = n["settings"][0]
            zero, one = (v >> start for v in facts[args[0]])
        elif k == "concatenator_2":
            shift = g.out_width(args[0])
            zero, one = (lo | (hi << shift) for lo, hi in zip(facts[args[0]], facts[args[1]]))
        elif k == "mux_word":
            zero, one = (a & b for a, b in zip(facts[args[1]], facts[args[2]]))
        elif k in ("not_word", "not_bit"):
            one, zero = facts[args[0]]
        elif k in ("lsl", "lsr") and (amount := g._const_value(args[1])) is not None:
            amount = min(amount, n["bits"])
            z, o = facts[args[0]]
            if k == "lsl":
                zero, one = (z << amount) | ((1 << amount)-1), o << amount
            else:
                zero, one = (z >> amount) | (mask ^ (mask >> amount)), o >> amount
        elif k == "equal":
            (az, ao), (bz, bo) = (facts[x] for x in args)
            zero = int(bool(((az & bo) | (ao & bz)) & ((1 << n["bits"])-1)))
        elif k in ASSOCIATIVE:
            op = ASSOCIATIVE[k]
            zero, one = facts[args[0]]
            for src in args[1:]:
                z, o = facts[src]
                if op == "and":
                    zero, one = zero | z, one & o
                elif op == "or":
                    zero, one = zero & z, one | o
                else:
                    zero, one = (zero & z) | (one & o), (zero & o) | (one & z)
        facts[i] = zero & mask, one & mask
    return facts


def simplify_known(g, i, facts):
    node = g.nodes[i]
    width = node["out_bits"]
    mask = (1 << width) - 1
    z, o = facts[i]
    if (z | o) == mask:
        return g.const(o, width)
    op = ASSOCIATIVE.get(node["kind"])
    if op in ("and", "or") and len(node["inputs"]) == 2:
        a, b = node["inputs"]
        for x, y in ((a, b), (b, a)):
            if g.out_width(x) != width:
                continue
            # x & y == x when every possible one in x is a guaranteed one in y.
            # Dual rule for x | y.
            cover = facts[x][0] | facts[y][1] if op == "and" else facts[x][1] | facts[y][0]
            if cover & mask == mask:
                return x
    return None


ASSOCIATIVE = {k: k.split("_")[0] for k in (
    "and_bit", "or_bit", "xor_bit", "and_3_bit", "or_3_bit",
    "and_word", "or_word", "xor_word",
)}


class LogicTrees:
    """Plan maximal single-use trees; shared roots remain available for reuse."""

    def __init__(self, g, pure, grouped, uses, counts):
        self.g = g
        self.counts = counts
        self.uses = uses
        self.grouped = grouped
        self.groups = defaultdict(list)
        self.depth = {}
        self.next_id = len(g.nodes)
        self.ops = {}
        self.internal = set()
        for i in pure - grouped:
            n = g.nodes[i]
            op = ASSOCIATIVE.get(n["kind"])
            if op and all(g.out_width(x) == n["bits"] and
                          not g.nodes[x]["kind"].startswith("switch_") for x in n["inputs"]):
                self.ops[i] = op
        for i, op in self.ops.items():
            self.internal.update(x for x in g.nodes[i]["inputs"]
                                 if uses[x] == 1 and self.ops.get(x) == op)

    def record_depth(self, i, out):
        for j in range(self.next_id, len(self.g.nodes)):
            self.depth[j] = 1 + max((self.depth.get(x, 0) for x in self.g.nodes[j]["inputs"]), default=-1)
        self.next_id = len(self.g.nodes)
        if out == i:
            self.depth[i] = 1 + max((self.depth.get(x, 0) for x in live_inputs(self.g.nodes[i])), default=-1)

    def _combine(self, op, width, terms):
        """Merge shallow signals first; a binary first merge handles even arity."""
        heap = [(self.depth.get(x, 0), x) for x in terms]
        heapify(heap)
        ternary = width == 1 and op in ("and", "or")
        while len(heap) > 1:
            degree = 3 if ternary and len(heap) % 2 else 2
            group = [heappop(heap) for _ in range(degree)]
            args = [x for _, x in group]
            if degree == 3:
                value = (self.g.and3 if op == "and" else self.g.or3)(*args)
            else:
                kind = op + ("_bit" if width == 1 else "_word")
                value = self.g._comb(kind, width, args)
            heappush(heap, (group[-1][0] + 1, value))
        return heap[0][1]

    def _merge_masks(self, terms, width):
        # OR of equal constant contributions: (s ? C : 0) | (t ? C : 0).
        g = self.g
        buckets = defaultdict(list)
        for x in terms:
            n = g.nodes[x]
            if x in self.grouped or self.uses[x] != 1 or n["kind"] != "mux_word":
                continue
            sel, a, b = n["inputs"]
            if g.out_width(sel) != 1 or g.nodes[sel]["kind"].startswith("switch_"):
                continue
            if g._const_value(a) == 0 and g._const_value(b) is not None:
                buckets[b].append((x, sel))
        for mask, entries in buckets.items():
            if len(entries) < 2:
                continue
            terms.difference_update(x for x, _ in entries)
            sel = self._combine("or", 1, [s for _, s in entries])
            terms.add(g.mux(sel, g.const(0, width), mask, width))
            self.counts["merge_masks"] += len(entries) - 1

    def rewrite(self, i, aliases):
        if i not in self.ops or i in self.internal:
            return None
        g, op = self.g, self.ops[i]
        width = g.out_width(i)
        stack = list(g.nodes[i]["inputs"])
        leaves = []
        while stack:
            src = stack.pop()
            if src in self.internal:
                stack.extend(g.nodes[src]["inputs"])
            else:
                leaves.append(aliases.get(src, src))
        terms = set(leaves)
        if op == "xor":
            terms = {x for x, count in Counter(leaves).items() if count % 2}
            if not terms:
                self.counts["xor_cancel"] += 1
                return g.const(0, width)
        signature = frozenset(terms)
        # Index each available group by one required operand. Reuse only
        # disjoint subsets, including across distinct output cones.
        candidates = [entry for x in sorted(terms) for entry in self.groups[op, width, x]
                      if len(entry[0]) <= len(terms)]
        for subset, root in sorted(candidates, key=lambda item: -len(item[0])):
            if subset <= terms and root not in terms:
                terms.difference_update(subset)
                terms.add(root)
                self.counts["reuse_group"] += 1
        if width == 1 and op in ("and", "or"):
            compare_sets(g, terms, op, self.uses, self.grouped, self.counts)
        if op == "or" and width > 1:
            self._merge_masks(terms, width)
        out = self._combine(op, width, terms)
        if len(signature) > 1:
            self.groups[op, width, min(signature)].append((signature, out))
        if out != i:
            self.counts["logic_tree"] += 1
        return out
