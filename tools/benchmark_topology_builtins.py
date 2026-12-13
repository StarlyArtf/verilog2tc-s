"""Compare channels and topology on deterministic local circuit topologies."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_config import LayoutConfig
from verilog2tc.tc_layout_debug import write_debug
from verilog2tc.tc_topology_benchmark import compare_layouts


def chain():
    graph = TCNetlist("chain")
    value = graph.cc_input(1, "a")
    for _ in range(5):
        value = graph.not1(value)
    graph.cc_output(value, 1, "y")
    return graph


def fanout():
    graph = TCNetlist("fanout")
    source = graph.cc_input(1, "shared")
    for index in range(9):
        graph.cc_output(source, 1, f"y[{index}]")
    return graph


def shared_consumers():
    graph = TCNetlist("shared_consumers")
    a, b, c = (graph.cc_input(1, label) for label in ("a", "b", "c"))
    for index, value in enumerate((
        graph.and1(a, b), graph.or1(a, b), graph.xor1(a, b), graph.not1(c),
    )):
        graph.cc_output(value, 1, f"y{index}")
    return graph


def full_adder():
    graph = TCNetlist("full_adder")
    a, b, carry = (graph.cc_input(1, label) for label in ("a", "b", "carry"))
    propagate = graph.xor1(a, b)
    total = graph.xor1(propagate, carry)
    carry_out = graph.or1(graph.and1(a, b), graph.and1(propagate, carry))
    graph.cc_output(total, 1, "sum")
    graph.cc_output(carry_out, 1, "carry_out")
    return graph


def ripple(width=4):
    graph = TCNetlist("ripple4")
    a, b = (graph.cc_input(width, label) for label in ("a", "b"))
    carry = graph.cc_input(1, "carry_in")
    bits = []
    for bit in range(width):
        lhs, rhs = graph.slice(a, bit, 1), graph.slice(b, bit, 1)
        propagate = graph.xor1(lhs, rhs)
        bits.append(graph.xor1(propagate, carry))
        carry = graph.or1(graph.and1(lhs, rhs), graph.and1(propagate, carry))
    graph.cc_output(graph.concat_many(bits), width, "sum")
    graph.cc_output(carry, 1, "carry")
    return graph


def mux8():
    graph = TCNetlist("mux8")
    data = [graph.cc_input(8, f"d{index}") for index in range(8)]
    selects = [graph.cc_input(1, f"s{index}") for index in range(3)]
    low = [graph.mux(selects[0], data[index], data[index + 1], 8)
           for index in range(0, 8, 2)]
    middle = [graph.mux(selects[1], low[index], low[index + 1], 8)
              for index in range(0, 4, 2)]
    root = graph.mux(selects[2], middle[0], middle[1], 8)
    graph.cc_output(root, 8, "selected")
    return graph


def register_bank():
    graph = TCNetlist("register_bank")
    enable = graph.cc_input(1, "enable")
    data = graph.cc_input(8, "data")
    for bit in range(8):
        register = graph.register(1, enable, graph.slice(data, bit, 1))
        graph.instance_paths[register] = (f"registers[{bit}]",)
        graph.cc_output(register, 1, f"q{bit}")
    return graph


DESIGNS = {
    "chain": chain,
    "fanout": fanout,
    "shared_consumers": shared_consumers,
    "full_adder": full_adder,
    "ripple4": ripple,
    "mux8": mux8,
    "register_bank": register_bank,
}


def main():
    output = ROOT / "out/topology/builtins"
    output.mkdir(parents=True, exist_ok=True)
    results = {}
    config = LayoutConfig()
    for name, factory in DESIGNS.items():
        graph = factory()

        def export(layout, blob, stats, debug, elapsed, *, design=name):
            directory = output / design / layout
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "circuit.data").write_bytes(blob)
            write_debug(
                directory / "layout_debug", debug, graph,
                layout=True, routing=True, svg=True,
            )

        results[name] = compare_layouts(
            graph, config, layouts=("channels", "topology"), observer=export,
        )
        topology = results[name]["topology"]
        print(
            f"{name}: channels={results[name]['channels']['area']} "
            f"topology={topology['area']} fallback={topology['fallback']} "
            f"selected={topology['selected']}"
        )
    (output / "comparison.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
