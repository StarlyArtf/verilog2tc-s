"""Pre-LLVM approximation of SimpleX conditional sinking on a TC netlist."""
from collections import Counter


# Count HIR work separately from machine work. Unknown, stateful and access
# operations are boundaries. A nested Cond is costed without its own arms.
_COST = {"mul": 2, "div": 8, "mod": 8, "mux_word": 2,
         "add": 1, "neg": 1, "inc": 1, "equal": 1, "less_s": 1, "less_u": 1,
         "lsl": 1, "lsr": 1, "asr": 1, "clz": 1, "ctz": 1}
for _op in ("and", "or", "xor", "not", "nand", "nor", "xnor"):
    for _width in ("word", "bit"):
        _COST[f"{_op}_{_width}"] = 1 + int(_op in ("nand", "nor", "xnor"))
_COST.update(and_3_bit=2, or_3_bit=2)


def estimate_lcm(g, minimum=5, max_depth=8, *, arm_work=None):
    """Only charge a producer once all its uses belong to this arm.

    A round walks one more definition, starting at depth zero. The backend's
    cond expansion rounds are independent of this definition depth.
    """
    uses = Counter(x for n in g.nodes for x in n["inputs"])
    branches = sunk = cheap = work = 0
    for n in g.nodes:
        if n["kind"] != "mux_word":
            continue
        for arm, root in enumerate(n["inputs"][1:]):
            if uses[root] != 1:
                continue
            pending = Counter()
            frontier = [root]
            cost = count = 0
            for depth in range(max_depth + 1):
                following = []
                for i in frontier:
                    node = g.nodes[i]
                    k = node["kind"]
                    if k not in _COST:
                        continue
                    cost += _COST[k]
                    count += 1
                    if k == "mux_word":
                        continue
                    for src in node["inputs"]:
                        pending[src] += 1
                        if pending[src] == uses[src]:
                            following.append(src)
                if not following:
                    break
                frontier = following
            if cost >= minimum and count:
                branches += 1
                sunk += count
                work += cost
                if arm and arm_work is not None:
                    arm_work[n["inputs"][0]] += cost
            else:
                cheap += count
    return dict(minimum=minimum, max_depth=max_depth, branches=branches,
                candidates=sunk, below_threshold=cheap, work=work)


def mask_mux(g, i, args, masks, grouped):
    """Propagate (selector, active-high) for exact all-or-nothing masks."""
    node = g.nodes[i]
    k, w = node["kind"], node["out_bits"]
    if w == 1:
        return None

    def bit(x):
        n = g.nodes[x]
        if x in grouped or n["kind"].startswith("switch_"):
            return None
        if n["kind"] == "not_bit":
            src = n["inputs"][0]
            if src in grouped or g.nodes[src]["kind"].startswith("switch_"):
                return None
            return src, False
        return x, True

    def mask(x):
        return bit(x) if g.out_width(x) == 1 else masks.get(x)

    def arm(x):
        n = g.nodes[x]
        if x in grouped or n["kind"] != "mux_word" or g.out_width(x) != w:
            return None
        s, a, b = n["inputs"]
        control = bit(s)
        if control is None or any(g.nodes[j]["kind"].startswith("switch_") for j in (a, b)):
            return None
        if g._const_value(a) == 0:
            return control[0], control[1], b
        if g._const_value(b) == 0:
            return control[0], not control[1], a

    if k == "switch_word" and i in g.broadcast_masks:
        control = bit(args[0])
        if control and g._const_value(args[1]) == (1 << w) - 1:
            masks[i] = control
    elif k == "mux_word":
        s, a, b = args
        pair = g._const_value(a), g._const_value(b)
        full = (1 << w) - 1
        control = bit(s)
        if control and pair in ((0, full), (full, 0)):
            masks[i] = control[0], control[1] ^ (pair[0] == full)
    elif k == "concatenator_2":
        lo, hi = map(mask, args)
        if lo and lo == hi:
            masks[i] = lo
    elif k == "not_word" and args[0] in masks:
        s, high = masks[args[0]]
        masks[i] = s, not high
    elif k == "and_word":
        for j, x in enumerate(args):
            if (x in masks and g.out_width(x) == g.out_width(args[1-j]) == w
                    and not g.nodes[args[1-j]]["kind"].startswith("switch_")):
                s, high = masks[x]
                zero, data = g.const(0, w), args[1-j]
                return g.mux(s, zero, data, w) if high else g.mux(s, data, zero, w)
    elif k == "or_word":
        left, right = map(arm, args)
        if left and right and left[0] == right[0] and left[1] != right[1]:
            high, low = (left, right) if left[1] else (right, left)
            return g.mux(high[0], low[2], high[2], w)
    return None


def _bypass(g, op, a, b, width):
    """Return an equivalent wire/constant, or None when computation is needed."""
    x, y = g._const_value(a), g._const_value(b)
    if x is not None and y is not None:
        return g._comb(op, width, [a, b])
    if op in ("div", "mod"):
        # TC unsigned semantics: x / 0 = all ones, x % 0 = x.
        if y == 0:
            return a if op == "mod" else g.const(-1, width)
        if y == 1:
            return a if op == "div" else g.const(0, width)
        if op == "mod" and x == 0:
            return a
        return None
    if op in ("lsl", "lsr", "asr"):
        return a if x == 0 or y == 0 else None
    for value, source, other in ((x, a, b), (y, b, a)):
        if value == 0:
            return source if op in ("mul", "and_word") else other
        if op == "mul" and value == 1:
            return other
        if value == (1 << width) - 1 and op in ("and_word", "or_word"):
            return source if op == "or_word" else other
    return None


def _specialize(g, x, sel, arm, uses, grouped, pure, depth=0):
    """Propagate a known selector through a private ALU path.

    A shared selector can be bypassed locally. Shared arithmetic stays intact.
    """
    if depth > 8 or x in grouped or x not in pure:
        return x
    n = g.nodes[x]
    args = n["inputs"]
    if any(g.nodes[j]["kind"].startswith("switch_") for j in args):
        return x
    if n["kind"] == "mux_word":
        return args[arm + 1] if args[0] == sel else x
    if uses[x] != 1 or n["kind"] not in _COST:
        return x
    inputs = [_specialize(g, j, sel, arm, uses, grouped, pure, depth + 1) for j in args]
    if inputs == args:
        return x
    return g._comb(n["kind"], n["bits"], inputs, n["settings"],
                   n["custom_string"], n["out_bits"])


def shared_divisors(g, uses, grouped, pure):
    """A guarded denominator may feed quotient and remainder together."""
    eligible = Counter()
    for i in pure - grouped:
        n = g.nodes[i]
        if n["kind"] in ("div", "mod"):
            den = n["inputs"][1]
            if uses[den] > 1 and g.nodes[den]["kind"] == "mux_word":
                eligible[den] += 1
    return {x for x, count in eligible.items() if count == uses[x]}


def branch_mux(g, i, args, uses, grouped, pure, stats, divisors):
    """Make private arithmetic conditional without cloning a live operator."""
    node = g.nodes[i]
    op, width = node["kind"], node["out_bits"]
    if width <= 1 or op not in ("mux_word", "div", "mod", "mul", "add",
                                 "and_word", "or_word", "xor_word", "lsl", "lsr", "asr"):
        return None

    def private_mux(x):
        n = g.nodes[x]
        if (x not in pure or x in grouped or n["kind"] != "mux_word"
                or (uses[x] != 1 and x not in divisors)
                or any(g.nodes[j]["kind"].startswith("switch_") for j in n["inputs"])):
            return None
        return n["inputs"]

    if op == "mux_word":
        # s ? v : (t ? v : z) -> (s | t) ? v : z, including inverted arms.
        sel, *arms = args
        specialized = [_specialize(g, x, sel, j, uses, grouped, pure)
                       for j, x in enumerate(arms)]
        if specialized != arms:
            stats["lcm_specialize"] += 1
            return g.mux(sel, *specialized, width)
        for j, shared in enumerate(arms):
            inner = private_mux(arms[1-j])
            if inner and shared in inner[1:] and g._const_value(shared) is None:
                t, lo, hi = inner
                active = g.or1(sel if j else g.not1(sel), t if hi == shared else g.not1(t))
                stats["lcm_shared_arm"] += 1
                return g.mux(active, lo if hi == shared else hi, shared, width)
        return None

    left, right = map(private_mux, args)
    if not (left or right):
        return None
    if op == "or_word" and left and right:
        # OR of two gated uses of the same value needs only one consumer.
        def gated(m):
            s, lo, hi = m
            if g._const_value(lo) == 0:
                return hi, s, True
            if g._const_value(hi) == 0:
                return lo, s, False

        a, b = gated(left), gated(right)
        if a and b and a[0] == b[0]:
            active = g.or1(*(s if high else g.not1(s) for _, s, high in (a, b)))
            stats["lcm_shared_arm"] += 1
            return g.mux(active, g.const(0, width), a[0], width)

    # Lift a selector to the output only when at least one arm folds away.
    # Both operand MUXes can be removed when driven by the same selector.
    for sel in dict.fromkeys(m[0] for m in (left, right) if m):
        pairs = [[m[j] if m and m[0] == sel else x
                  for m, x in zip((left, right), args)] for j in (1, 2)]
        results = [_bypass(g, op, a, b, width) for a, b in pairs]
        if results == [None, None]:
            continue
        for j, value in enumerate(results):
            if value is None:
                results[j] = g._comb(op, node["bits"], pairs[j], out_bits=width)
        stats["lcm_bypass_" + op] += 1
        return g.mux(sel, *results, width)
    return None
