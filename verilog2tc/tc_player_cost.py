"""Static proxy for the 20261213 tc-toolkit compiler. Never loads game code."""
from collections import Counter
from functools import reduce

from .tc_dispatch import estimate_fdp
from .tc_lcm import estimate_lcm
from .tc_primitives import DECODER_PIN, DECODER_PINS, SEQ_KINDS, live_inputs

PROFILE = "tc-toolkit-20261213"
# Relative work, not latency. Ignore representation-only casts and pointer offsets.
WEIGHTS = dict(trunc=0, zext=0, bitcast=0, getelementptr=0, ret=0,
               mul=3, udiv=12, urem=12, call=3)


def _tick(g, ir):
    """One SSA value per signal. Read old state before emitting any writes."""
    module = ir.Module(name="tc")
    word, flag = ir.IntType(64), ir.IntType(1)
    signature = ir.FunctionType(ir.VoidType(), [word.as_pointer()])
    tick = ir.Function(module, signature, "tick")
    b = ir.IRBuilder(tick.append_basic_block("entry"))
    values = {}

    def slot(i):
        return b.gep(tick.args[0], [word(i)])

    def cast(x, t):
        if x.type == t:
            return x
        return b.trunc(x, t) if x.type.width > t.width else b.zext(x, t)

    def external(name, args, result):
        # Opaque RAM accesses retain ordering and their individual enables.
        args = [cast(x, word) for x in args]
        if name not in module.globals:
            ir.Function(module, ir.FunctionType(result, [word]*len(args)), name)
        return b.call(module.globals[name], args)

    def lower(i, n):
        k, ids = n["kind"], live_inputs(n)
        t = ir.IntType(g.out_width(i))
        args = [values[j] for j in ids]
        if k in SEQ_KINDS or k == "cc_input" or (k == "sram_read" and not ids):
            return cast(b.load(slot(i)), t)
        if k in ("constant", "off", "on"):
            return t(g._const_value(i))
        if k in ("sram", "sram_read"):
            return cast(external("ram_read", [word(i), *args], word), t)
        a = args[0]
        if k == "cc_output":
            return a
        if k in DECODER_PINS:
            decoded = b.shl(t(1), cast(a, t))
            return b.select(args[1], t(0), decoded) if k == "decoder_3" else decoded
        if k in (DECODER_PIN, "static_indexer"):
            return cast(b.lshr(a, a.type(n["settings"][0])), t)
        if k == "concatenator_2":
            return b.or_(cast(a, t), b.shl(cast(args[1], t), t(a.type.width)))
        if k.startswith(("switch_", "mux_")):
            return b.select(a, args[2], args[1]) if len(args) == 3 else b.select(a, args[1], t(0))
        if k in ("equal", "less_u", "less_s"):
            cmp = b.icmp_signed if k == "less_s" else b.icmp_unsigned
            return cmp("==" if k == "equal" else "<", *args)
        if k in ("lsl", "lsr", "asr"):
            count = cast(args[1], word)
            large = b.icmp_unsigned(">=", count, word(t.width))
            amount = cast(b.select(large, word(t.width-1), count), t)
            shifted = {"lsl": b.shl, "lsr": b.lshr, "asr": b.ashr}[k](a, amount)
            return shifted if k == "asr" else b.select(large, t(0), shifted)
        if k in ("div", "mod"):
            zero = b.icmp_unsigned("==", args[1], t(0))
            divisor = b.select(zero, t(1), args[1])
            result = (b.udiv if k == "div" else b.urem)(a, divisor)
            return b.select(zero, t(-1) if k == "div" else a, result)
        if k in ("clz", "ctz"):
            return (b.ctlz if k == "clz" else b.cttz)(a, flag(0))
        if k == "inc":
            return b.add(a, t(1))
        if k in ("add", "mul", "neg"):
            return getattr(b, k)(*args)
        op = k.split("_")[0]
        if op == "not":
            return b.not_(a)
        base = {"nand": "and", "nor": "or", "xnor": "xor"}.get(op, op)
        if base in ("and", "or", "xor"):
            result = reduce({"and": b.and_, "or": b.or_, "xor": b.xor}[base], args)
            return result if base == op else b.not_(result)
        raise ValueError(f"Unsupported player cost primitive {k}")

    for i in g.topo_order():
        n = g.nodes[i]
        if n["kind"] not in ("sram_bank", "sram_write"):
            values[i] = lower(i, n)
    for i, n in enumerate(g.nodes):
        k = n["kind"]
        if k == "cc_output":
            b.store(cast(values[i], word), slot(i))
        elif k in SEQ_KINDS:
            enable, data = (values[j] for j in n["inputs"])
            old = values[i]
            hold = b.add(old, old.type(1)) if k == "counter" else old
            b.store(cast(b.select(enable, data, hold), word), slot(i))
        elif k in ("sram", "sram_write", "sram_read"):
            pending = n["inputs"][len(live_inputs(n)):]
            if pending:
                external("ram_sample" if k == "sram_read" else "ram_write",
                         [word(i), *(values[j] for j in pending)], ir.VoidType())
    b.ret_void()
    return str(module)


def _sinkable(instructions, rounds=5, minimum=5):
    """Conservative LCM opportunity estimate using the archive's opt.ini thresholds.

    Follow single-use operands of select arms only. Stop at other selects,
    memory, calls or potentially trapping arithmetic. Shared work must stay live.
    """
    safe = {"add", "sub", "mul", "and", "or", "xor", "shl", "lshr", "ashr",
            "icmp", "zext", "sext", "trunc", "bitcast"}
    inputs = {i: list(i.operands) for i in instructions}
    uses = Counter(x for args in inputs.values() for x in args)
    ops = {i: i.opcode for i in instructions}
    total = 0
    for inst, args in inputs.items():
        if ops[inst] != "select":
            continue
        for arm in args[1:]:
            frontier = [arm]
            count = 0
            for _ in range(rounds):
                private = [x for x in frontier if uses[x] == 1 and ops.get(x) in safe]
                if not private:
                    break
                count += sum(WEIGHTS.get(ops[x], 1) for x in private)
                frontier = [v for x in private for v in inputs[x]]
            if count >= minimum:
                total += count
    return total


def estimate(graph):
    """Run LLVM's O2 module pipeline on a proxy tick, without executing it."""
    arm_work = Counter()
    lcm = estimate_lcm(graph, arm_work=arm_work)
    fdp = estimate_fdp(graph, arm_work)
    try:
        from llvmlite import binding as llvm, ir
    except (ImportError, OSError):
        return dict(profile=PROFILE, backend="structural", lcm=lcm, fdp=fdp, reason="llvmlite unavailable")
    llvm.initialize_native_target()
    llvm.initialize_native_asmprinter()
    target = llvm.Target.from_default_triple()
    with llvm.create_context() as context, llvm.parse_assembly(_tick(graph, ir), context) as module:
        module.triple = llvm.get_default_triple()
        module.verify()

        def instructions():
            return [i for block in module.get_function("tick").blocks for i in block.instructions]

        before = len(instructions())
        with target.create_target_machine(cpu="generic", opt=2) as machine, \
                llvm.create_pipeline_tuning_options(speed_level=2) as options, \
                llvm.create_pass_builder(machine, options) as builder, \
                builder.getModulePassManager() as passes:
            module.data_layout = str(machine.target_data)
            passes.run(module, builder)
        body = instructions()
        after = Counter(i.opcode for i in body)
        return dict(profile=PROFILE, backend="llvm-o2", lcm=lcm, fdp=fdp, llvm=".".join(map(str, llvm.llvm_version_info)),
                    target=module.triple, before=before, after=len(body), sinkable=_sinkable(body),
                    opcodes=dict(sorted(after.items())),
                    work=sum(WEIGHTS.get(op, 1)*n for op, n in after.items()))
