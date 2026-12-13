"""
End-to-end test suite for verilog2tc:
  Compiles 3 Verilog test designs -> Yosys -> TC-IR -> A* 0-DRC -> circuit.data
  and verifies 100% bit-exact equivalence against Icarus Verilog (`iverilog`).
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from verilog2tc.cli import compile_verilog_to_tc

TESTS = [
    ("test_alu.v", "full_alu", 200, {"add", "mul", "div", "mod", "inc", "neg", "lsl", "lsr", "asr", "and_word", "or_word", "xor_word", "not_word", "nand_word", "nor_word", "xnor_word", "equal", "less_u", "less_s", "mux_word"}),
    ("test_bitops.v", "bitops_unit", 200, {"clz", "ctz", "lsl", "lsr", "switch_word", "mux_word", "and_bit", "or_bit"}),
    ("test_counter_fsm.v", "counter_fsm", 200, {"counter", "register_word", "register_bit", "add"}),
]


def main():
    out_root = os.path.join(ROOT, "out")
    all_kinds = set()
    for fname, top, cycles, must_have in TESTS:
        print(f"\n==================== TEST: {top} ({fname}) ====================")
        vpath = os.path.join(ROOT, "tests", fname)
        out_dir = os.path.join(out_root, top)
        stats = compile_verilog_to_tc(
            verilog_files=[vpath],
            output_path=out_dir,
            top_module=top,
            verify=True,
            cycles=cycles,
            verbose=True,
        )
        used = set(stats["kind_counts"].keys())
        if used & {"rol", "ror"}:
            raise AssertionError(f"Native rotate emitted in {top}")
        all_kinds |= used
        missing = must_have - used
        if missing:
            raise AssertionError(f"Test '{top}' did not use expected native TC primitives: {sorted(missing)}")
        print(f"  [OK] All expected native TC primitives used: {sorted(must_have)}")

    print(f"\nALL 3 END-TO-END TESTS PASSED! Total unique TC primitives verified: {len(all_kinds)}")
    print("  Primitives:", ", ".join(sorted(all_kinds)))


if __name__ == "__main__":
    main()
