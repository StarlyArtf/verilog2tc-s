"""Row-stable Foundry pins with optional exact slot locks."""
import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .tc_binary import parse_circuit_bytes
from .tc_geometry import external_offset, footprint, IO_CELL_SIZE
from .tc_workshop import LOW, HIGH
from .tc_pin_planner import DIRECTIONS, PinPlan, _group, _open_sides, _shifted


def pin_map(blob):
    board = parse_circuit_bytes(blob, legacy_fallback=False)
    if not board["custom_id"]:
        raise ValueError("Expected a Foundry custom component")
    pins = {}
    for c in board["components"]:
        if c["kind"] not in DIRECTIONS:
            continue
        name = c["user_label"]
        if not name or name in pins:
            raise ValueError(f"Missing or duplicate pin name {name!r}")
        pins[name] = dict(direction=DIRECTIONS[c["kind"]], bits=c["word_size"],
                          slot=list(external_offset(c["pos"])))
    return pins


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate pin map key {key!r}")
        result[key] = value
    return result


def check_pin_access(parts, shapes=None):
    """Check exterior grid rays against other ports and projected logic, never wires."""
    slots = {}
    occupied = set()
    for index, c in enumerate(parts):
        if c["kind"] in DIRECTIONS:
            slot = external_offset(c["pos"])
            if slot in slots:
                raise ValueError(f"{c['user_label']} and {slots[slot]} share exterior slot {slot}")
            slots[slot] = c["user_label"]
        else:
            shape = shapes[index] if shapes is not None else footprint(c["kind"], c["pos"], c["rot"])
            occupied.update(map(external_offset, shape.body))
            occupied.update(map(external_offset, shape.inputs))
            occupied.update(map(external_offset, shape.outputs))
    return _open_sides(slots, occupied)


def validate_pins(pins, graph=None, *, policy="strict", mode=None):
    if policy not in ("strict", "partial"):
        raise ValueError("Pin policy must be strict or partial")
    if not isinstance(pins, dict):
        raise ValueError("Expected a JSON object keyed by port name")
    if mode is not None and mode not in ("fixed", "horizontal"):
        raise ValueError("Pin mode must be horizontal or fixed")
    slots = {}
    for name, spec in pins.items():
        if not isinstance(spec, dict) or spec.keys() - {"mode"} != {"direction", "bits", "slot"}:
            raise ValueError(f"{name}: expected direction, bits and slot")
        if spec.get("mode", "horizontal") not in ("horizontal", "fixed"):
            raise ValueError(f"{name}: pin mode must be horizontal or fixed")
        slot = spec["slot"]
        if (not isinstance(slot, list) or len(slot) != 2 or
                any(type(v) is not int or not LOW <= v * IO_CELL_SIZE <= HIGH for v in slot)):
            raise ValueError(f"{name}: invalid Foundry slot {slot}")
        if tuple(slot) in slots:
            raise ValueError(f"{name} and {slots[tuple(slot)]} share exterior slot {slot}")
        slots[tuple(slot)] = name
    if mode is not None:
        pins = {name: dict(spec, mode=mode) for name, spec in pins.items()}
    # Pins moving together cannot resolve a blockage within their own group.
    for group in ("fixed", "input", "output"):
        _open_sides({slot: name for slot, name in slots.items()
                     if _group(pins[name]) == group})
    if graph is not None:
        expected = {n["label"]: (DIRECTIONS[n["kind"]], n["bits"])
                    for n in graph.nodes if n["kind"] in DIRECTIONS}
        if pins.keys() - expected.keys() or (policy == "strict" and pins.keys() != expected.keys()):
            raise ValueError(f"Pin map mismatch: missing {sorted(expected.keys()-pins.keys())}, "
                             f"unknown {sorted(pins.keys()-expected.keys())}")
        for name, spec in pins.items():
            direction, bits = expected[name]
            if type(spec["bits"]) is not int or (spec["direction"], spec["bits"]) != (direction, bits):
                raise ValueError(f"{name}: expected {direction} with {bits} bits")
    return pins


def load_pins(path, graph, *, mode=None, policy="strict"):
    path = Path(path)
    pins = (pin_map(path.read_bytes()) if path.suffix.lower() == ".data" else
            json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique))
    return validate_pins(pins, graph, policy=policy, mode=mode)


def verify_slots(blob, requested, canvas):
    """Compare serialized slots with the exact accepted translations."""
    moves = canvas.get("pin_expansion", {})
    expected = _shifted(requested, moves.get("left", 0), moves.get("right", 0))
    for spec in expected.values():
        spec.pop("mode", None)
    expected.update(canvas.get("auto_pins", {}))
    if pin_map(blob) != expected:
        raise ValueError("Foundry pin map changed on readback")


_active = ContextVar("foundry_pin_plan", default=None)


@contextmanager
def pin_planning(graph, pins, *, preserve=False):
    """One immutable interface per search, with independent frames per candidate."""
    token = _active.set(PinPlan(graph, pins, preserve=preserve) if pins else None)
    try:
        yield _active.get()
    finally:
        _active.reset(token)


def pin_plan(graph=None):
    plan = _active.get()
    return plan if graph is None or (plan and plan.graph is graph) else None
