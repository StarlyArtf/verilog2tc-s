"""Row-stable Foundry pins with optional exact slot locks."""
import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .tc_binary import parse_circuit_bytes
from .tc_geometry import external_offset, footprint, slot_anchor
from .tc_workshop import LOW, HIGH
from .tc_pin_constraints import (
    MODES, OPTIONS, RAYS, _open_sides, check_options, extended, group_key, legal_delta, side_of,
)
from .tc_pin_planner import DIRECTIONS, PinPlan, _shifted


def pin_map(blob):
    return board_pins(parse_circuit_bytes(blob, legacy_fallback=False))


def board_pins(board):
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


def check_pin_access(parts, shapes=None, *, offset=(0, 0)):
    """Check exterior grid rays against other ports and projected logic, never wires."""
    def project(point):
        return external_offset((point[0] + offset[0], point[1] + offset[1]))

    slots = {}
    occupied = set()
    for index, c in enumerate(parts):
        if c["kind"] in DIRECTIONS:
            slot = project(c["pos"])
            name = c.get("user_label", index)
            if slot in slots:
                raise ValueError(f"{name} and {slots[slot]} share exterior slot {slot}")
            slots[slot] = name
        else:
            shape = shapes[index] if shapes is not None else footprint(c["kind"], c["pos"], c["rot"])
            occupied.update(map(project, shape.body))
            occupied.update(map(project, shape.inputs))
            occupied.update(map(project, shape.outputs))
    return _open_sides(slots, occupied)


def validate_pins(pins, graph=None, *, policy="strict", mode=None, exclude=()):
    if policy not in ("strict", "partial"):
        raise ValueError("Pin policy must be strict or partial")
    if not isinstance(pins, dict):
        raise ValueError("Expected a JSON object keyed by port name")
    if mode is not None and mode not in MODES:
        raise ValueError(f"Unknown pin mode {mode!r}")
    slots, groups, normalized = {}, {}, {}
    for name, spec in pins.items():
        if (not isinstance(spec, dict) or not {"direction", "bits"} <= spec.keys()
                or spec.keys() - {"direction", "bits", "slot", *OPTIONS}):
            raise ValueError(f"{name}: expected direction, bits and pin options")
        if spec.get("mode", "horizontal") not in MODES:
            raise ValueError(f"{name}: unknown pin mode")
        if mode is not None:
            spec = dict(spec, mode=mode)
        check_options(name, spec, groups)
        normalized[name] = spec
        if spec.get("mode") == "auto" and "slot" not in spec:
            continue
        slot = spec.get("slot")
        if (not isinstance(slot, list) or len(slot) != 2 or
                any(type(v) is not int or not LOW <= slot_anchor(v) <= HIGH for v in slot)):
            raise ValueError(f"{name}: invalid Foundry slot {slot}")
        if tuple(slot) in slots:
            raise ValueError(f"{name} and {slots[tuple(slot)]} share exterior slot {slot}")
        slots[tuple(slot)] = name
    pins = normalized
    rigid = {}
    for slot, name in slots.items():
        spec = pins[name]
        if spec.get("mode") == "auto":
            continue
        key = "fixed" if spec.get("mode") == "fixed" else group_key(name, spec)
        rigid.setdefault(key, {})[slot] = name
    for group in rigid.values():
        access = _open_sides(group)
        for name, rays in access.items():
            side = pins[name].get("side")
            if side and RAYS[side] not in rays:
                raise ValueError(f"{name}: blocked {side} side within rigid group")
    if graph is not None:
        expected = {n["label"]: (DIRECTIONS[n["kind"]], n["bits"])
                    for n in graph.nodes if n["kind"] in DIRECTIONS and n["label"] not in exclude}
        if pins.keys() - expected.keys() or (policy == "strict" and pins.keys() != expected.keys()):
            raise ValueError(f"Pin map mismatch: missing {sorted(expected.keys()-pins.keys())}, "
                             f"unknown {sorted(pins.keys()-expected.keys())}")
        for name, spec in pins.items():
            direction, bits = expected[name]
            if type(spec["bits"]) is not int or (spec["direction"], spec["bits"]) != (direction, bits):
                raise ValueError(f"{name}: expected {direction} with {bits} bits")
    return pins


def read_pins(path):
    path = Path(path)
    return (pin_map(path.read_bytes()) if path.suffix.lower() == ".data" else
            json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique))


def load_pins(path, graph, *, mode=None, policy="strict"):
    return validate_pins(read_pins(path), graph, policy=policy, mode=mode)


def verify_slots(blob, requested, canvas):
    """Compare serialized slots with the exact accepted translations."""
    if extended(requested):
        actual = pin_map(blob)
        expected = dict(canvas.get("auto_pins", {}))
        groups = {}
        for name, spec in requested.items():
            if spec.get("mode") != "auto":
                delta = canvas["pin_deltas"][name]
                if not legal_delta(spec, delta) or groups.setdefault(group_key(name, spec), delta) != delta:
                    raise ValueError(f"{name}: invalid group translation")
                expected[name] = dict(direction=spec["direction"], bits=spec["bits"],
                                      slot=[a+b for a, b in zip(spec["slot"], delta)])
            side = side_of(spec)
            if side and RAYS[side] not in canvas["pin_access"][name]:
                raise ValueError(f"{name}: blocked {side} side on readback")
        if actual != expected:
            raise ValueError("Foundry pin map changed on readback")
        return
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
