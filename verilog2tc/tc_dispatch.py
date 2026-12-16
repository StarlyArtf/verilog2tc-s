"""Estimate surviving field controls and combine disjoint gated results."""
from collections import defaultdict

from .field_decode import MAX_KEY_BITS, _dispatch_cases, _score
from .tc_control import comparison, predicate_domains


def field_candidates(g):
    """Count distinct exact tests per TC value, before the game's LLVM O2."""
    values = defaultdict(set)
    for n in g.nodes:
        if n["kind"] != "equal" or not 2 <= n["bits"] <= MAX_KEY_BITS:
            continue
        test = comparison(g, n["id"])
        if test is not None:
            src, literal = test
            values[src].add(literal)
    fields = {}
    for src, keys in values.items():
        width, count = g.out_width(src), len(keys)
        score = _score(width, count, count)
        if score:
            fields[src] = dict(source=src, width=width, controls=count,
                               cases=_dispatch_cases(width, count), score=score)
    return fields


def estimate_fdp(g, arm_work):
    """Only the strongest field can win dispatch. Do not sum competing scores."""
    fields = field_candidates(g)
    if not fields:
        return dict(fields=0, score=0, cases=0, controls=0, linked_work=0)
    domains = predicate_domains(g, g.topo_order()) if arm_work else {}
    linked = defaultdict(int)
    for sel, work in arm_work.items():
        for src, keys in domains.get(sel, {}).items():
            if src in fields and keys:
                linked[src] += work
    best = max(fields, key=lambda x: (fields[x]["score"], linked[x], -x))
    return dict(fields=len(fields), linked_work=linked[best], **fields[best])


class DispatchPass:
    """Replace an OR of mutually exclusive gated words by a conditional."""

    def __init__(self, g, topo, pure, grouped, uses):
        self.g, self.uses = g, uses
        self.available = pure - grouped
        self.fields = field_candidates(g)
        self.domains = predicate_domains(g, topo) if self.fields else {}
        self.chains = {}

    def _arms(self, x, width):
        g = self.g
        if x not in self.available or self.uses[x] != 1 or g.out_width(x) != width:
            return ()
        if x in self.chains:
            return self.chains[x]
        n = g.nodes[x]
        if n["kind"] != "mux_word":
            return ()
        sel, zero, data = n["inputs"]
        if g._const_value(zero) != 0 or any(
                g.nodes[j]["kind"].startswith("switch_") for j in (sel, data)):
            return ()
        return ((sel, data),)

    def rewrite(self, i):
        g = self.g
        node = g.nodes[i]
        if not self.fields or node["kind"] != "or_word":
            return None
        width = g.out_width(i)
        # Index by original node, since earlier ORs may already have aliases.
        a, b = (self._arms(x, width) for x in node["inputs"])
        if not a or not b or len(a) + len(b) > 8:
            return None
        arms = a + b
        # Domains are necessary conditions. Missing or overlapping keys give
        # no proof, even when simulation happened to observe one-hot enables.
        common = {}
        for j, (sel, _) in enumerate(arms):
            domain = self.domains.get(sel, {})
            if not j:
                common = {src: keys for src, keys in domain.items() if src in self.fields and keys}
            else:
                common = {src: keys | domain[src] for src, keys in common.items()
                          if domain.get(src) and keys.isdisjoint(domain[src])}
            if not common:
                return None
        self.chains[i] = arms
        result = g.const(0, width)
        for sel, data in reversed(arms):
            result = g.mux(sel, result, data, width)
        return result
