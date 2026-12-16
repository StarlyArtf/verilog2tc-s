"""TC-specific optimization of word-level selects and pure combinational DAGs."""
from collections import Counter
from dataclasses import replace

from .tc_cost import PROFILES, measure, parse_level, score
from .tc_dispatch import DispatchPass
from .tc_egraph import SearchPass
from .tc_boolean import BooleanPass
from .tc_control import ControlPass
from .tc_lcm import branch_mux, mask_mux, shared_divisors
from .tc_logic import LogicTrees, known_bits, logic_depth, simplify_known
from .tc_state import rewrite_state
from .tc_regfile import infer_register_files
from .tc_wide import PHYSICAL_WORD_WIDTH as WORD


class TCOptimizer:
    def __init__(self, level=2, *, field_decode=False):
        self.requested = parse_level(level)
        self.profile = PROFILES.get(self.requested)
        self.level = 2 if self.profile else self.requested
        self.joint = self.profile == "simulation" and field_decode
        self.counts = Counter()
        self.selects = {}

    def lower_select(self, mapper, name, op, conns, width, signed):
        """Lower a nonnegative offset before a potentially exponential MUX expansion."""
        if not self.level or width > WORD:
            return None
        data, index = conns["A"], list(conns["B"])
        if not index or (signed and index[-1] != "0"):
            return None
        while index and index[-1] == "0":
            index.pop()
        if not index or not any(isinstance(bit, int) for bit in index):
            return None
        if any(not isinstance(bit, int) and bit != "0" for bit in index):
            return None
        size = len(data)
        if size < width or size < 2:
            return None
        # An aligned multiword table often consists of already available ports.
        # Keep its regular MUX tree and the corresponding layout provenance.
        if width > 1 and size % width == 0:
            if width & (width - 1):
                # Multiplication by a non-power-of-two stride is recognized
                # by the existing aligned word lowering.
                if mapper._match_same_cell([b for b in index if isinstance(b, int)]):
                    return None
            elif all(b == "0" for b in index[:width.bit_length()-1]):
                return None
        if size > WORD and (self.level < 2 or len(index) < 4):
            return None
        g = mapper.g
        offset_bits = (size - 1).bit_length()
        if len(index) > WORD:
            return None
        low = index[:offset_bits]
        if size <= WORD:
            source = mapper.resolve_bits(data)
            offset = mapper.resolve_bits(low)
            result = g.slice(g.lsr(source, offset, size), 0, width)
            strategy = "shift_extract"
        else:
            result = self._window(mapper, data, low, width)
            strategy = "word_window"
        # Do not let truncation of the selector wrap back to the first word.
        if len(index) > offset_bits:
            high = mapper.resolve_bits(index[offset_bits:])
            bits = g.out_width(high)
            valid = g.eq(high, g.const(0, bits), bits)
            result = g.mux(valid, g.const(0, width), result, bits=width)
        self.selects[name] = strategy
        self.counts[strategy] += 1
        report = g.wide_report
        key = "dynamic_word_select" if width == 1 else "dynamic_window_select"
        report[key + "_count"] += 1
        report["operations"].append(dict(kind=key, cell=name, operator=op, strategy=strategy,
                                         logical_width=size, output_width=width,
                                         selector_width=len(index)))
        return result

    @staticmethod
    def _window(mapper, data, index, width):
        """Use adjacent words and a funnel shift. Outside bits are zero."""
        g = mapper.g
        shift_bits = WORD.bit_length() - 1
        low, high = index[:shift_bits], index[shift_bits:]
        depth = len(high)
        count = 1 << depth
        # Only resolve the prefix addressable by the selector.
        need_next = width > 1 and (1 << len(low)) + width - 1 > WORD
        words = []
        for j in range(count + int(need_next)):
            chunk = data[j*WORD:(j+1)*WORD]
            words.append(mapper.resolve_bits(chunk, WORD) if chunk else g.const(0, WORD))

        def choose(start):
            level = words[start:start+count]
            for bit in high:
                sel = mapper.resolve_bits([bit])
                level = [g.mux(sel, a, b, WORD) for a, b in zip(level[::2], level[1::2])]
            return level[0]

        report = g.wide_report
        report["mux_tree_depth"] = max(report["mux_tree_depth"], depth)
        report["generated_mux_count"] += (count-1) * (1 + int(need_next))
        offset = mapper.resolve_bits(low)
        value = g.lsr(choose(0), offset, WORD)
        if need_next:
            # Split the complementary shift into 1 + (63 - offset), so
            # neither physical shifter ever sees a shift of 64.
            high_word = g.lsl(choose(1), g.const(1, 1), WORD)
            tail = g.lsl(high_word, g.notw(offset, shift_bits), WORD)
            value = g.orw(value, tail, WORD)
        return g.slice(value, 0, width)

    def run(self, graph):
        """Revisit rewritten consumers in topological order, then prune dead cones."""
        graph = graph.prune_unused()
        before = len(graph.nodes)
        depth = logic_depth(graph)
        files = []
        if self.level == 2:
            graph, files = infer_register_files(graph)
            if files:
                self.counts["register_file"] += len(files)
        passes = 0
        for _ in range((0, 1, 6)[self.level]):
            passes += 1
            graph, changed = self._round(graph)
            if not changed:
                break
        if self.level == 2:
            gates = Counter(n["kind"] for n in graph.nodes)
            graph, _ = self._round(graph, balance=True)
            passes += 1
            graph, _ = self._round(graph, boolean=True)
            passes += 1
            for kind in ("and_3_bit", "or_3_bit"):
                extra = sum(n["kind"] == kind for n in graph.nodes) - gates[kind]
                if extra > 0:
                    self.counts[kind] += extra
        graph.optimizer_report = dict(level=self.level, rounds=passes, rewrites=dict(self.counts),
                                      depth_before=depth, depth_final=logic_depth(graph), register_files=files,
                                      after_lowering=before, final=len(graph.nodes))
        graph.optimizer_report["cost"] = self._measure(graph)
        if self.profile:
            graph = self._search(graph)
        return graph

    def _measure(self, graph):
        metrics = measure(graph, player=self.profile == "simulation")
        if self.joint:
            metrics["joint"] = True
        return metrics

    def _search(self, baseline):
        graph = baseline
        original = baseline.optimizer_report["cost"]
        best = score(original, self.profile)
        stats = Counter()
        trials = []
        profiles = [self.profile]
        if original.get("player", {}).get("backend") == "llvm-o2":
            # Different local extraction objectives can expose cheaper LLVM folds.
            profiles.extend(("balanced", "size"))
        winner = original
        floor = original["player"]["fdp"]["score"] if self.joint else 0

        def explore(strategy, current, rounds=1, *, after=None):
            nonlocal graph, best, winner
            previous = score(original, self.profile)
            for _ in range(rounds):
                candidate, changed = self._round(current.prune_unused(), search=stats, strategy=strategy)
                if not changed:
                    break
                metrics = self._measure(candidate)
                key = score(metrics, self.profile)
                lost_field = self.joint and metrics["player"]["fdp"]["score"] < floor
                accepted = not lost_field and key < best
                trial = dict(strategy=strategy, metrics=metrics, score=key, accepted=accepted)
                if after:
                    trial["after"] = after
                if lost_field:
                    trial["rejected"] = "field_regression"
                trials.append(trial)
                if accepted:
                    graph, best, winner = candidate, key, metrics
                current = candidate
                # A lifted MUX may expose another identity one ALU stage later.
                if key >= previous and strategy != "branch":
                    break
                previous = key
            return current

        for strategy in profiles:
            explore(strategy, baseline, 3)
        if self.profile == "simulation":
            explore("lcm", baseline)
            seed = graph
            explore("branch", seed, 3)
            if self.joint and (floor or winner["player"]["fdp"]["score"]):
                # Generic lifting can hide the OR of gated values. Keep its
                # input as a separate starting point for field dispatch.
                merged = explore("dispatch", seed)
                if merged is not seed:
                    explore("branch", merged, 3, after="dispatch")
            for strategy in ("enable", "pack", "counter"):
                explore(strategy, graph)
        info = dict(profile=self.profile, baseline=original, trials=trials,
                    metrics=winner, **stats)
        if graph is not baseline:
            graph.layout_baseline = baseline
        graph.optimizer_report = dict(baseline.optimizer_report, level=self.requested,
                                      search=info, final=len(graph.nodes), depth_final=logic_depth(graph),
                                      cost=info["metrics"],
                                      selected="O2" if graph is baseline else "search")
        return graph

    def _round(self, g, *, balance=False, boolean=False, search=None, strategy=None):
        if strategy in ("enable", "pack", "counter"):
            return rewrite_state(g, strategy, search)
        uses = Counter(src for node in g.nodes for src in node["inputs"])
        aliases = {}
        # Only nodes interned by TCNetlist._comb are pure. Registers, RAM,
        # physical decoder pads and externally visible ports keep their IDs.
        pure = set(g._comb_cache.values())
        # A verified MUX tree or chunk is also a placement contract.
        grouped = {step.component for tree in g.mux_lowerings.values() for step in tree.steps}
        grouped.update(i for group in g.chunk_lowerings.values()
                       for chunk in group.chunks for i in chunk.components)
        order = {}
        original_size = len(g.nodes)
        topo = g.topo_order()
        facts = known_bits(g, topo) if self.level == 2 and not (balance or boolean or search is not None) else None
        control = ControlPass(g, topo, pure, grouped, uses, self.counts, facts) if facts else None
        trees = LogicTrees(g, pure, grouped, uses, self.counts) if balance else None
        logic = BooleanPass(g, pure, grouped, uses, self.counts) if boolean else None
        dispatch = DispatchPass(g, topo, pure, grouped, uses) if strategy == "dispatch" else None
        divisors = shared_divisors(g, uses, grouped, pure) if strategy == "branch" else None
        masks = {} if strategy == "lcm" else None
        explorer = (SearchPass(g, pure, grouped, uses, strategy, search)
                    if search is not None and strategy not in ("lcm", "branch", "dispatch") else None)
        for i in topo:
            if i not in pure:
                if trees:
                    trees.record_depth(i, i)
                continue
            n = g.nodes[i]
            args = [aliases.get(src, src) for src in n["inputs"]]
            start = len(g.nodes)
            protected = i in grouped or any(
                g.nodes[src]["kind"].startswith("switch_") and not (
                    masks is not None and n["kind"] == "and_word" and src in masks)
                for src in args)
            out = None
            if not protected:
                if masks is not None:
                    out = mask_mux(g, i, args, masks, grouped)
                    if out is not None and out != i:
                        search["mask_to_mux"] += 1
                elif dispatch:
                    out = dispatch.rewrite(i)
                    if out is not None:
                        search["dispatch_merge"] += 1
                elif strategy == "branch":
                    out = branch_mux(g, i, args, uses, grouped, pure, search, divisors)
                elif explorer:
                    out = explorer.rewrite(i, args, aliases)
                elif logic:
                    out = logic.rewrite(i, args, aliases)
                elif trees:
                    out = trees.rewrite(i, aliases)
                else:
                    if facts:
                        out = simplify_known(g, i, facts)
                        if out is not None:
                            out = aliases.get(out, out)
                            self.counts["known_bits"] += 1
                        else:
                            out = control.rewrite(i, args, aliases)
                    if out is None:
                        out = self._fold(g, n, args, uses)
            if out is None and args != n["inputs"]:
                # Reuse existing constant folding, identities and global value numbering.
                out = g._comb(n["kind"], n["bits"], args, n["settings"],
                              n["custom_string"], n["out_bits"])
                self.counts["rebuild"] += 1
            if trees:
                trees.record_depth(i, i if out is None else out)
            if out is not None and out != i:
                assert g.out_width(out) == n["out_bits"]
                aliases[i] = out
                for added in range(start, len(g.nodes)):
                    order[added] = i
                    for table in (g.instance_paths, g.provenance):
                        if i in table:
                            table[added] = table[i]
        if not aliases:
            return g, False
        for n in g.nodes[:original_size]:
            if n["id"] not in pure:
                n["inputs"] = [aliases.get(src, src) for src in n["inputs"]]
        # Keep logical names and references on the surviving equivalent value.
        for old, new in aliases.items():
            if old in g.signal_bits:
                g.signal_bits[new] = tuple(sorted(set(g.signal_bits.get(new, ())) | set(g.signal_bits[old])))
            for table in (g.net_hints, g.instance_paths, g.provenance):
                if old in table:
                    table.setdefault(new, table[old])
        refs = {i: aliases.get(i, i) for i in range(original_size)}
        for key, tree in g.mux_lowerings.items():
            updated = tree.remap(refs)
            steps = []
            for step in updated.steps:
                if step.component is not None:
                    node = g.nodes[step.component]
                    if node["kind"] != "mux_word" or tuple(node["inputs"]) != step.inputs:
                        step = replace(step, component=None, disposition="simplified")
                steps.append(step)
            g.mux_lowerings[key] = replace(updated, steps=tuple(steps))
        for key, group in g.chunk_lowerings.items():
            g.chunk_lowerings[key] = group.remap(refs)
        for key, op in g.lowering_operations.items():
            g.lowering_operations[key] = op.remap(refs)
        return g.prune_unused(placement_order=order), True

    def _fold(self, g, n, args, uses):
        k, bits = n["kind"], n["bits"]

        def emit(rule, node):
            self.counts[rule] += 1
            return node

        if k == "static_indexer":
            src = g.nodes[args[0]]
            start = n["settings"][0]
            if src["kind"] == "static_indexer":
                return emit("merge_slices", g.slice(src["inputs"][0], start + src["settings"][0], bits))
            if src["kind"] == "concatenator_2":
                lo, hi = src["inputs"]
                split = g.out_width(lo)
                if start + bits <= split or start >= split:
                    part, base = (lo, 0) if start < split else (hi, split)
                    return emit("slice_concat", g.slice(part, start-base, bits))
            return None
        if k == "mux_word":
            sel, a, b = args
            if a == b:
                return emit("mux_same", a)
            for arm, src in enumerate((a, b)):
                inner = g.nodes[src]
                if inner["kind"] == k and inner["inputs"][0] == sel:
                    arms = [a, b]
                    arms[arm] = inner["inputs"][arm+1]
                    return emit("mux_reselect", g.mux(sel, *arms, bits))
        elif k in ("and_bit", "and_word", "or_bit", "or_word", "xor_bit", "xor_word", "add", "mul"):
            a, b = args
            op = k.split("_")[0]
            for x, y in ((a, b), (b, a)):
                inner = g.nodes[y]
                if inner["out_bits"] != bits or g.out_width(x) != bits:
                    continue
                if inner["kind"] in ("not_bit", "not_word") and inner["inputs"][0] == x:
                    if op in ("and", "or", "xor"):
                        return emit("complement", g.const(0 if op == "and" else -1, bits))
                if inner["kind"] == "neg" and op == "add" and inner["inputs"][0] == x:
                    return emit("cancel_neg", g.const(0, bits))
                if len(inner["inputs"]) != 2:
                    continue
                if x in inner["inputs"]:
                    if (op, inner["kind"].split("_")[0]) in (("and", "or"), ("or", "and")):
                        return emit("absorb", x)
                    if inner["kind"] == k and op in ("and", "or", "xor"):
                        other = inner["inputs"][1-inner["inputs"].index(x)]
                        return emit("idempotent" if op != "xor" else "xor_cancel", y if op != "xor" else other)
                if self.level >= 2 and inner["kind"] == k and uses[y] == 1 and g._const_value(x) is not None:
                    for j, z in enumerate(inner["inputs"]):
                        if g._const_value(z) is not None:
                            const = g._comb(k, bits, [x, z])
                            return emit("reassociate", g._comb(k, bits, [inner["inputs"][1-j], const]))
        else:
            return None
        if self.level < 2 or uses[a] != 1 or uses[b] != 1:
            return None
        left, right = g.nodes[a], g.nodes[b]
        shared = left["kind"]
        allowed = {"or_word": ("and_word",), "and_word": ("or_word",),
                   "or_bit": ("and_bit",), "and_bit": ("or_bit",),
                   "add": ("mul",), "mux_word": ("add", "mul", "and_word", "or_word", "xor_word")}
        if shared != right["kind"] or shared not in allowed.get(k, ()):
            return None
        for ix, x in enumerate(left["inputs"]):
            if x in right["inputs"]:
                u = left["inputs"][1-ix]
                v = right["inputs"][1-right["inputs"].index(x)]
                merged = g.mux(sel, u, v, bits) if k == "mux_word" else g._comb(k, bits, [u, v])
                return emit("share_operator", g._comb(shared, bits, [x, merged]))
        return None
