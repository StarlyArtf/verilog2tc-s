"""Read-only electrical hypergraph and layout hints derived from TC-IR."""

from collections import Counter, defaultdict
from dataclasses import dataclass
import re
from typing import TYPE_CHECKING

from .tc_primitives import PIN_LAYOUT, SEQ_KINDS, STATE_PORTS, latched_input, live_inputs, wire_inputs

HIGH_FANOUT = 6

if TYPE_CHECKING:
    from .tc_ir import TCNetlist


@dataclass(frozen=True)
class Pin:
    node: int
    index: int                 # -1 is the driver
    offset: tuple[int, int]
    role: str
    width: int
    name: str

    @property
    def heading(self) -> tuple[int, int]:
        return (1, 0) if self.index < 0 else (-1, 0)


@dataclass(frozen=True)
class Net:
    id: int
    width: int
    driver: Pin
    sinks: tuple[Pin, ...]
    names: tuple[str, ...]
    bits: tuple[tuple[str, int, int], ...]   # alias, HDL index, native wire bit
    role: str
    feedback: bool
    high_fanout: bool

    @property
    def priority(self) -> int:
        return 3 if self.role in ("CLOCK", "RESET", "ENABLE") else 2 if self.feedback or self.high_fanout else 1


def pin_role(kind: str, index: int) -> str:
    if kind in ("sram_read", "sram_write"):
        return ("ENABLE", "ADDRESS", "DATA")[index]
    if kind == "sram":
        return ("ENABLE", "ADDRESS", "ENABLE", "ADDRESS", "DATA")[index]
    if kind in SEQ_KINDS or kind.startswith("switch_"):
        return "ENABLE" if index == 0 else "DATA"
    if kind == "decoder_3" and index == 1:
        return "CONTROL"
    if kind.startswith("mux_") and index == 0:
        return "CONTROL"
    return "DATA"


def pin_name(kind: str, index: int) -> str:
    if index < 0:
        return "q" if kind in SEQ_KINDS else "out"
    if kind in ("sram_read", "sram_write"):
        return kind[5:] + "_" + ("enable", "address", "data")[index]
    if kind == "sram":
        return ("read_enable", "read_address", "write_enable", "write_address", "write_data")[index]
    if kind in SEQ_KINDS or kind.startswith("switch_"):
        return ("enable", "data")[index]
    if kind.startswith("mux_"):
        return ("select", "zero", "one")[index]
    if kind == "concatenator_2":
        return ("low", "high")[index]
    if kind == "decoder_3":
        return ("select", "disable")[index]
    return f"in{index}"


def analyze_nets(graph: "TCNetlist") -> dict[int, Net]:
    ancestry = [0] * len(graph.nodes)
    for node in graph.topo_order():
        n = graph.nodes[node]
        if n["kind"] in STATE_PORTS:
            ancestry[node] = 1 << node
        for source in live_inputs(n):
            ancestry[node] |= ancestry[source]

    fanout = defaultdict(list)
    for n in graph.nodes:
        offsets, _ = PIN_LAYOUT[n["kind"]]
        for i, (source, offset) in enumerate(zip(wire_inputs(n), offsets, strict=True)):
            if source < 0 or source >= len(graph.nodes) or graph.nodes[source]["kind"] == "cc_output":
                raise ValueError(f"Invalid driver {source} for component {n['id']} pin {i}")
            fanout[source].append(
                Pin(n["id"], i, offset, pin_role(n["kind"], i), graph.out_width(source), pin_name(n["kind"], i))
            )

    nets = {}
    for node, pins in sorted(fanout.items()):
        n = graph.nodes[node]
        bits = graph.signal_bits.get(node, ())
        names = tuple(sorted({alias for alias, _, _ in bits} | ({n["label"]} if n["label"] else set())))
        tokens = {token.lower() for name in names for token in re.split(r"[^A-Za-z0-9]+", name)}
        feedback = any(
            latched_input(graph.nodes[pin.node], pin.index)
            and ancestry[node] & (1 << pin.node)
            for pin in pins
        )
        roles = Counter(pin.role for pin in pins)
        if n["kind"] in ("constant", "on", "off"):
            role = "CONSTANT"
        elif graph.out_width(node) == 1 and tokens & {"rst", "reset", "srst"}:
            role = "RESET"
        elif graph.out_width(node) == 1 and tokens & {"clk", "clock"}:
            role = "CLOCK"
        elif roles["ENABLE"] > 0 and roles["ENABLE"] >= roles["DATA"]:
            role = "ENABLE"
        elif feedback:
            role = "FEEDBACK"
        elif roles["CONTROL"] > 0 and roles["CONTROL"] >= roles["DATA"]:
            role = "CONTROL"
        elif tokens & {"addr", "address"}:
            role = "ADDRESS"
        else:
            role = "DATA" if names or graph.out_width(node) > 1 else "UNKNOWN"
        hint = graph.net_hints.get(node, {}).get("tc_role", "").upper()
        if role != "CONSTANT" and hint in ("DATA", "ADDRESS", "CONTROL", "CLOCK", "RESET", "ENABLE", "FEEDBACK"):
            role = hint
        width = graph.out_width(node)
        driver = Pin(node, -1, PIN_LAYOUT[n["kind"]][1], role, width, pin_name(n["kind"], -1))
        nets[node] = Net(node, width, driver, tuple(pins), names, bits, role, feedback, len(pins) >= HIGH_FANOUT)
    return nets


def instance_path(graph: "TCNetlist", node: int) -> tuple[str, ...]:
    return graph.instance_paths.get(node, ())


def repeated_key(graph: "TCNetlist", node: int) -> tuple:
    n = graph.nodes[node]
    kind = n["kind"]
    path = instance_path(graph, node)
    prefix = tuple(re.sub(r"\[\d+\]", "[]", part) for part in path)
    if kind in SEQ_KINDS:
        return ("storage", prefix, kind, n["bits"])
    if kind.startswith(("mux_", "decoder_")) or kind in ("add", "inc", "less_u", "less_s"):
        inputs = tuple(graph.nodes[source]["kind"] for source in n["inputs"])
        return ("parallel", prefix, kind, n["bits"], inputs)
    if kind == "static_indexer":
        return ("bits", n["inputs"][0], n["bits"])
    return ()


def bus_groups(nets: dict[int, Net]) -> dict[str, tuple[tuple[int, int], ...]]:
    """Genuine split-bit buses, keeping each native multibit wire atomic."""
    aliases = defaultdict(dict)
    conflicts = set()
    for net in nets.values():
        if net.width != 1:
            continue
        for name, index, _ in net.bits:
            prior = aliases[name].setdefault(index, net.id)
            if prior != net.id:
                conflicts.add(name)
    return {
        name: tuple(sorted(bits.items())) for name, bits in sorted(aliases.items())
        if name not in conflicts and len(bits) > 1 and len(set(bits.values())) == len(bits)
    }


def strongly_connected(adjacency: list[list[int]]) -> list[tuple[int, ...]]:
    """Iterative Tarjan SCC, including self-loops."""
    index = {}
    low = {}
    active = set()
    stack = []
    cycles = []

    def enter(node):
        index[node] = low[node] = len(index)
        stack.append(node)
        active.add(node)
        return node, iter(adjacency[node])

    for root in range(len(adjacency)):
        if root in index:
            continue
        frames = [enter(root)]
        while frames:
            node, neighbors = frames[-1]
            target = next(neighbors, None)
            if target is not None:
                if target not in index:
                    frames.append(enter(target))
                elif target in active:
                    low[node] = min(low[node], index[target])
                continue
            frames.pop()
            if frames:
                parent = frames[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                members = []
                while stack:
                    member = stack.pop()
                    active.remove(member)
                    members.append(member)
                    if member == node:
                        break
                if len(members) > 1 or node in adjacency[node]:
                    cycles.append(tuple(sorted(members)))
    return sorted(cycles)
