"""Backward bit demand and control-network rewrites for the TC word IR."""
from collections import defaultdict


def demanded_bits(g, topo, pure, grouped):
    """Union every consumer's demand. Seed latched inputs before walking the DAG."""
    full = [(1 << n["out_bits"]) - 1 for n in g.nodes]
    demand = [0] * len(full)
    for i, n in enumerate(g.nodes):
        if i not in pure or i in grouped:
            for src in n["inputs"]:
                demand[src] = full[src]
    for i in reversed(topo):
        if i not in pure or i in grouped:
            continue
        n = g.nodes[i]
        k, args, mask = n["kind"], n["inputs"], demand[i]
        if k == "static_indexer":
            needs = [mask << n["settings"][0]]
        elif k == "concatenator_2":
            needs = [mask, mask >> g.out_width(args[0])]
        elif k == "mux_word":
            needs = [1, mask, mask]
        elif k in ("and_word", "or_word", "xor_word", "not_word",
                   "nand_word", "nor_word", "xnor_word"):
            needs = [mask] * len(args)
        elif k in ("add", "inc", "neg", "mul"):
            # Carry, borrow and partial products can affect every higher bit.
            needs = [(1 << mask.bit_length()) - 1] * len(args)
        elif k in ("lsl", "lsr") and (amount := g._const_value(args[1])) is not None:
            amount = min(amount, n["bits"])
            needs = [mask >> amount if k == "lsl" else mask << amount, full[args[1]]]
        else:
            needs = [full[x] for x in args]
        for src, need in zip(args, needs, strict=True):
            demand[src] |= need & full[src]
    return demand


def simplify_demand(g, i, mask, facts):
    """Only replace by same-width values agreeing on all observable bits."""
    n = g.nodes[i]
    width = n["out_bits"]
    if mask == (1 << width) - 1 or width == 1:
        return None
    z, o = facts[i]
    if mask & ~(z | o) == 0:
        return g.const(o & mask, width)
    k, args = n["kind"], n["inputs"]
    if k == "mux_word":
        _, a, b = args
        # Two buses can share a variable low/high field even if their
        # padding differs. Keep the original width for other IR contracts.
        left, right = g.nodes[a], g.nodes[b]
        if left["kind"] == right["kind"] == "concatenator_2":
            lo, hi = left["inputs"]
            x, y = right["inputs"]
            split = g.out_width(lo)
            if (lo == x and mask >> split == 0) or (hi == y and mask & ((1 << split)-1) == 0):
                return a
    elif k in ("and_word", "or_word", "xor_word", "add"):
        a, b = args
        for x, y in ((a, b), (b, a)):
            if g.out_width(x) != width:
                continue
            required = (1 << mask.bit_length()) - 1 if k == "add" else mask
            neutral = facts[y][1 if k == "and_word" else 0]
            if required & ~neutral == 0:
                return x
    return None


def comparison(g, i):
    """Return the full-width source and literal of an exact equality."""
    n = g.nodes[i]
    if n["kind"] != "equal":
        return None
    a, b = n["inputs"]
    if g._const_value(a) is not None:
        a, b = b, a
    value = g._const_value(b)
    if (value is not None and g.out_width(a) == g.out_width(b) == n["bits"]
            and not g.nodes[a]["kind"].startswith("switch_")):
        return a, value
    return None


def predicate_domains(g, topo):
    """Necessary equalities when a bit is true. Missing keys mean unrestricted."""
    domains = {}
    for i in topo:
        node = g.nodes[i]
        if node["out_bits"] != 1:
            continue
        test = comparison(g, i)
        if test:
            domains[i] = {test[0]: frozenset((test[1],))}
        elif node["kind"] in ("and_bit", "and_3_bit", "or_bit", "or_3_bit"):
            conjunction = node["kind"].startswith("and")
            inputs = [domains.get(x, {}) for x in node["inputs"]]
            keys = set(inputs[0])
            for row in inputs[1:]:
                if conjunction:
                    keys.update(row)
                else:
                    keys.intersection_update(row)
            # Forget information rather than truncate a set of possible values.
            facts = {}
            for src in sorted(keys)[:16]:
                values = [row[src] for row in inputs if src in row]
                allowed = (frozenset.intersection if conjunction else frozenset.union)(*values)
                if len(allowed) <= 64:
                    facts[src] = allowed
            if facts:
                domains[i] = facts
    return domains


def redundant_guard(g, i, domains):
    """Drop !hit & data if data already requires a different selector value."""
    a, b = g.nodes[i]["inputs"]
    for guard, data in ((a, b), (b, a)):
        n = g.nodes[guard]
        if n["kind"] != "not_bit":
            continue
        test = comparison(g, n["inputs"][0])
        if test:
            allowed = domains.get(data, {}).get(test[0])
            if allowed is not None and test[1] not in allowed:
                return data
    return None


def compare_sets(g, terms, op, uses, grouped, counts):
    """Reduce disjunctions only if all combinations of the varying bits occur."""
    buckets = defaultdict(dict)
    for x in sorted(terms):
        match = comparison(g, x)
        if match and x not in grouped:
            src, literal = match
            buckets[src][literal] = x
    for src, tests in buckets.items():
        if len(tests) < 2:
            continue
        if op == "and":
            counts["compare_conflict"] += 1
            terms.clear()
            terms.add(g.const(0, 1))
            return
        width = g.out_width(src)
        base = min(tests)
        varying = 0
        for value in tests:
            varying |= value ^ base
        if len(tests) != 1 << varying.bit_count():
            continue
        fixed = ((1 << width)-1) ^ varying
        if fixed == 0:
            combined = g.const(1, 1)
        elif any(uses[x] != 1 for x in tests.values()):
            continue
        else:
            # Contiguous fixed bits need only one indexer, no mask constant.
            offset = (fixed & -fixed).bit_length()-1
            bits = fixed.bit_count()
            if fixed >> offset == (1 << bits)-1:
                field = g.slice(src, offset, bits)
                target = base >> offset
                if bits == 1:
                    combined = field if target else g.not1(field)
                else:
                    combined = g.eq(field, g.const(target, bits), bits)
            elif len(tests) >= 4:
                field = g.andw(src, g.const(fixed, width), width)
                combined = g.eq(field, g.const(base, width), width)
            else:
                continue
        terms.difference_update(tests.values())
        terms.add(combined)
        counts["compare_set"] += 1


def packed_test(g, args, bits, grouped):
    """Lower {flag,...,flag} == 0/all-ones without materializing a word."""
    src, constant = args
    if g._const_value(src) is not None:
        src, constant = constant, src
    value = g._const_value(constant)
    if value not in (0, (1 << bits)-1) or g.out_width(src) != bits:
        return None
    stack, flags = [src], []
    while stack:
        x = stack.pop()
        n = g.nodes[x]
        if x in grouped or n["kind"].startswith("switch_"):
            return None
        if n["kind"] == "concatenator_2":
            stack.extend(n["inputs"])
        elif g.out_width(x) == 1:
            flags.append(x)
        else:
            return None
    if len(flags) < 2:
        return None
    if len(flags) == 2 and not value:
        return g.nor1(*flags)
    combine = g.and1 if value else g.or1
    while len(flags) > 1:
        flags = [combine(a, b) for a, b in zip(flags[::2], flags[1::2])] + (
            flags[-1:] if len(flags) % 2 else [])
    return flags[0] if value else g.not1(flags[0])


def simplify_mux(g, args, bits, uses, grouped, counts):
    sel, a, b = args
    control = g.nodes[sel]
    if control["kind"] == "not_bit" and uses[sel] == 1:
        counts["mux_invert"] += 1
        return g.mux(control["inputs"][0], b, a, bits)
    # A complete priority chain on one selector has an unreachable default.
    # Rebuild only private stages so other consumers keep their original value.
    first = comparison(g, sel)
    if not first or g.out_width(first[0]) > 6:
        return None
    src, value = first
    choices = {value: (sel, b)}
    tail = a
    while tail not in grouped and uses[tail] == 1:
        node = g.nodes[tail]
        if node["kind"] != "mux_word" or node["bits"] != bits:
            break
        key, tail, arm = node["inputs"]
        test = comparison(g, key)
        if not test or test[0] != src:
            break
        choices.setdefault(test[1], (key, arm))
        if len(choices) == 1 << g.out_width(src):
            items = list(choices.values())
            counts["mux_complete"] += 1
            if all(uses[key] == 1 for key, _ in items):
                # All comparators disappear. Use the original selector bits.
                level = [choices[j][1] for j in range(len(items))]
                for pos in range(g.out_width(src)):
                    bit = g.slice(src, pos, 1)
                    level = [g.mux(bit, x, y, bits) for x, y in zip(level[::2], level[1::2])]
                return level[0]
            result = items[-1][1]
            for key, arm in reversed(items[:-1]):
                result = g.mux(key, result, arm, bits)
            return result
    return None


def narrow_low(g, src, bits, uses, grouped):
    """(wide_op({hi,a}, {hi,b}))[k-1:0] only needs a k-bit operation."""
    node = g.nodes[src]
    if src in grouped or uses[src] != 1 or g.out_width(src) <= bits:
        return None
    operations = {"add": g.add, "mul": g.mul, "and_word": g.andw,
                  "or_word": g.orw, "xor_word": g.xorw}
    make = operations.get(node["kind"])
    if make is None:
        return None
    parts = []
    for x in node["inputs"]:
        n = g.nodes[x]
        if x in grouped:
            return None
        if n["kind"] == "concatenator_2" and g.out_width(n["inputs"][0]) == bits:
            part = n["inputs"][0]
            if g.nodes[part]["kind"].startswith("switch_"):
                return None
            parts.append(part)
        elif g._const_value(x) is not None:
            parts.append(None)
        else:
            return None
    operands = [g.const(g._const_value(x), bits) if part is None else part
                for part, x in zip(parts, node["inputs"])]
    return make(*operands, bits)


class ControlPass:
    """Analyze the original DAG once. Apply proven substitutions to remapped inputs."""

    def __init__(self, g, topo, pure, grouped, uses, counts, facts):
        self.g = g
        self.grouped = grouped
        self.uses = uses
        self.counts = counts
        self.facts = facts
        self.demand = demanded_bits(g, topo, pure, grouped)
        self.domains = predicate_domains(g, topo)

    def rewrite(self, i, args, aliases):
        g = self.g
        n = g.nodes[i]
        k, bits = n["kind"], n["bits"]
        if k.startswith("switch_"):
            return None
        rule = "demand_bits"
        out = simplify_demand(g, i, self.demand[i], self.facts)
        if out is not None:
            out = aliases.get(out, out)
        elif k == "and_bit":
            rule = "redundant_guard"
            src = redundant_guard(g, i, self.domains)
            out = aliases.get(src, src)
        elif k == "equal":
            rule = "packed_test"
            out = packed_test(g, args, bits, self.grouped)
        elif k == "static_indexer" and n["settings"][0] == 0:
            rule = "narrow_low"
            out = narrow_low(g, args[0], bits, self.uses, self.grouped)
        elif k == "mux_word":
            return simplify_mux(g, args, bits, self.uses, self.grouped, self.counts)
        if out is not None:
            self.counts[rule] += 1
        return out
