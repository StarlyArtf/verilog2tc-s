"""Bounded equality saturation of small, same-width TC combinational cones."""
from collections import defaultdict

from .tc_cost import local_weight

ASSOC = {"and", "or", "xor", "add", "mul"}
INVERT = {"and": "nand", "or": "nor", "xor": "xnor"}
INVERT.update({v: k for k, v in INVERT.items()})
DUAL = {"and": "or", "or": "and"}
DISTRIBUTE = {**DUAL, "mul": "add"}
WORD_OPS = {"add", "mul", "neg", "mux_word"}


def operator(node):
    k = node["kind"]
    if k in WORD_OPS:
        return k
    name, _, suffix = k.partition("_")
    if suffix in ("bit", "word") and (name in INVERT or name == "not"):
        return name
    if k in ("and_3_bit", "or_3_bit"):
        return name + "3"
    return None


def native(op, width):
    if op in WORD_OPS:
        return op
    if op in ("and3", "or3"):
        return op[:-1] + "_3_bit"
    return op + ("_bit" if width == 1 else "_word")


class Full(Exception):
    """Local candidate cap reached. Extract the best known equivalent."""


class EGraph:
    """One union-find per cut. Leaves are opaque physical signal IDs."""

    LIMIT = 96
    ROUNDS = 3

    def __init__(self, width):
        self.width = width
        self.parent = []
        self.nodes = []
        self.memo = {}

    def find(self, x):
        while x != self.parent[x]:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, x, y):
        a, b = self.find(x), self.find(y)
        self.parent[max(a, b)] = min(a, b)

    def key(self, op, args):
        if op == "leaf":
            return op, args
        ids = tuple(self.find(x) for x in args)
        if op not in ("mux_word", "not", "neg"):
            ids = tuple(sorted(ids))
        return op, ids

    def add(self, op, *args):
        key = self.key(op, args)
        if key not in self.memo:
            idx = len(self.nodes)
            if idx >= self.LIMIT:
                raise Full
            self.memo[key] = idx
            self.nodes.append(key)
            self.parent.append(idx)
        return self.find(self.memo[key])

    def rebuild(self):
        # Merging children may make two existing parents congruent.
        while True:
            memo = {}
            changed = False
            for i, (op, args) in enumerate(self.nodes):
                key = self.key(op, args)
                other = memo.setdefault(key, i)
                if self.find(i) != self.find(other):
                    self.union(i, other)
                    changed = True
            self.memo = memo
            if not changed:
                return

    def expand(self, owner, op, args, classes):
        add = self.add
        if op == "leaf":
            return
        if op in ("not", "neg"):
            for inner, xs in classes[args[0]]:
                if inner == op:
                    self.union(owner, xs[0])
                if op == "not" and inner in INVERT:
                    self.union(owner, add(INVERT[inner], *xs))
                if op == "not" and inner in DUAL:
                    self.union(owner, add(DUAL[inner], *(add("not", x) for x in xs)))
            return
        if op in ("and3", "or3"):
            for i in range(3):
                self.union(owner, add(op[:-1], args[i], add(op[:-1], args[i-1], args[i-2])))
            return
        if op == "mux_word":
            sel, a, b = args
            if a == b:
                self.union(owner, a)
            for p, x in classes[a]:
                for q, y in classes[b]:
                    if p != q or p not in ASSOC:
                        continue
                    for shared in sorted(set(x).intersection(y)):
                        left, right = x[1-x.index(shared)], y[1-y.index(shared)]
                        self.union(owner, add(p, shared, add(op, sel, left, right)))
            return
        if op in INVERT and op not in DUAL and op != "xor":
            self.union(owner, add("not", add(INVERT[op], *args)))
        if op not in ASSOC:
            return
        a, b = args
        if a == b and op in DUAL:
            self.union(owner, a)
        for left, right in ((a, b), (b, a)):
            for inner, xs in classes[right]:
                if inner == op:
                    x, y = xs
                    if op == "xor" and left in xs:
                        self.union(owner, xs[1-xs.index(left)])
                    if self.width == 1 and op in DUAL:
                        self.union(owner, add(op+"3", left, x, y))
                    self.union(owner, add(op, add(op, left, x), y))
                    self.union(owner, add(op, add(op, left, y), x))
                if inner == DUAL.get(op) and left in xs:
                    self.union(owner, left)
                if inner == DISTRIBUTE.get(op):
                    x, y = xs
                    self.union(owner, add(inner, add(op, left, x), add(op, left, y)))
                if inner == "mux_word":
                    sel, x, y = xs
                    self.union(owner, add(inner, sel, add(op, left, x), add(op, left, y)))
        for p, x in classes[a]:
            for q, y in classes[b]:
                if p == q and DISTRIBUTE.get(p) == op:
                    for shared in sorted(set(x).intersection(y)):
                        u, v = x[1-x.index(shared)], y[1-y.index(shared)]
                        self.union(owner, add(p, shared, add(op, u, v)))
                if p == q == "not" and op in DUAL:
                    self.union(owner, add("not", add(DUAL[op], x[0], y[0])))
                if p == q == "mux_word" and x[0] == y[0]:
                    self.union(owner, add(p, x[0], add(op, x[1], y[1]), add(op, x[2], y[2])))

    def saturate(self):
        for _ in range(self.ROUNDS):
            before = len(self.nodes), tuple(self.parent)
            classes = defaultdict(list)
            for (op, args), idx in self.memo.items():
                classes[self.find(idx)].append((op, args))
            try:
                for owner, nodes in classes.items():
                    for op, args in nodes:
                        self.expand(owner, op, args, classes)
            except Full:
                self.rebuild()
                break
            self.rebuild()
            if before == (len(self.nodes), tuple(self.parent)):
                break

    def extract(self, root, profile):
        """Relax acyclic realizations. Costs count shared subexpressions once."""
        best = {}
        depth_weight = {"balanced": 9, "simulation": 2, "size": 0}[profile]
        for _ in range(12):
            changed = False
            for (op, args), idx in self.memo.items():
                cls = self.find(idx)
                if op == "leaf":
                    expr, cost, depth = args[0], {}, 0
                else:
                    if not all(x in best for x in args):
                        continue
                    children = [best[x] for x in args]
                    expr = (native(op, self.width), tuple(v[1] for v in children))
                    cost = {}
                    for child in children:
                        cost.update(child[2])
                    cost[expr] = local_weight(expr[0], profile)
                    depth = 1 + max(child[3] for child in children)
                score = sum(cost.values()) + depth_weight * depth, len(cost), depth
                if cls not in best or score < best[cls][0]:
                    best[cls] = score, expr, cost, depth
                    changed = True
            if not changed:
                break
        return best[self.find(root)]


class SearchPass:
    """Use small private cones and retain shared signals as reusable inputs."""

    def __init__(self, graph, pure, grouped, uses, profile, stats):
        self.g, self.profile, self.stats = graph, profile, stats
        self.free = {i for i in pure - grouped if operator(graph.nodes[i]) and not any(
            graph.nodes[x]["kind"].startswith("switch_") for x in graph.nodes[i]["inputs"])}
        self.uses = uses
        self.fragments = {}
        self.existing = {}

    def shared(self, i, args, aliases):
        # Canonical multiset keys allow different associations and arities
        # to reuse the same earlier result across outputs.
        n = self.g.nodes[i]
        op = operator(n).removesuffix("3")
        if op not in ASSOC:
            return None
        kind = op, n["bits"]
        leaves = []
        for old, x in zip(n["inputs"], args):
            leaves.extend(self.fragments.get((kind, old), (x,)))
        if len(leaves) > 64:
            return None
        signature = tuple(sorted(leaves))
        self.fragments[kind, i] = signature
        prev = self.existing.setdefault((kind, signature), i)
        if prev != i:
            self.stats["shared"] += 1
            return aliases.get(prev, prev)
        return None

    def rewrite(self, i, args, aliases):
        if i not in self.free:
            return None
        prev = self.shared(i, args, aliases)
        if prev is not None:
            return prev
        g = self.g
        width = g.out_width(i)
        eg = EGraph(width)
        visited = set()

        def seed(x, depth):
            n = g.nodes[x]
            if (x not in self.free or g.out_width(x) != width or depth >= 4
                    or (x != i and self.uses[x] != 1) or len(visited) >= 12):
                return eg.add("leaf", aliases.get(x, x))
            visited.add(x)
            return eg.add(operator(n), *(seed(child, depth+1) for child in n["inputs"]))

        root = seed(i, 0)
        if len(visited) < 2:
            return None
        score, _, _, _ = eg.extract(root, self.profile)
        eg.saturate()
        self.stats["cuts"] += 1
        self.stats["enodes"] += len(eg.nodes)
        self.stats["saturated_limit"] += int(len(eg.nodes) == eg.LIMIT)
        improved, expr, _, _ = eg.extract(root, self.profile)
        if improved >= score:
            return None

        def build(term):
            if isinstance(term, int):
                return term
            kind, inputs = term
            return g._comb(kind, width, [build(x) for x in inputs])

        self.stats["extracted"] += 1
        return build(expr)
