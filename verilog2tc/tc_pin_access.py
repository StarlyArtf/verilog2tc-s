"""Shared physical pin replay and bounded first-track assignment."""

from dataclasses import dataclass

from .tc_physical_geometry import capture_geometry, pin_diagnostics


@dataclass(frozen=True)
class PinAccessOption:
    component_id: int
    pin_id: int
    net_id: int
    pin_position: tuple
    access_point: tuple
    escape_path: tuple
    cost: int


def replay_pin_access(graph, positions, rotations, wires, *, candidate="readback", scope="circuit"):
    contract = capture_geometry(graph, positions, rotations, wires)
    pins = {(pin.node, pin.index): pin for pin in contract.pin_access}
    diagnostics = []
    for issue in pin_diagnostics(contract, candidate, scope):
        pin = pins[issue["component"], issue["pin"]]
        code = "UNSUPPORTED_ACCESS_PATTERN" if pin.committed else "ACCESS_CONFLICT"
        diagnostics.append({**issue, "code": code, "reason": issue["code"],
                            "committed_access_points": pin.committed})
    return contract, diagnostics


def bounded_joint_access(router, pins, budget=256):
    """Match simultaneous first stubs using MazeRouter's vertex legality.

    Physical paths may subsequently choose another valid terminal approach.
    The assignment is planning evidence. Readback proves actual connectivity.
    """
    options = {}
    for pin in pins:
        key = pin.node, pin.index
        # A committed route already proves this pin's choice against occupancy.
        available = pin.committed or pin.available
        options[key] = sorted((
            PinAccessOption(pin.node, pin.index, pin.net_id, pin.point, access,
                            (pin.point, access), int(access != pin.preferred))
            for access in available if router._can_commit(pin.net_id, [pin.point, access])
        ), key=lambda option: (option.cost, option.access_point))
    keys = sorted(options, key=lambda key: (len(options[key]), key))
    chosen = []
    occupied = {}
    visits = 0

    def search(index):
        nonlocal visits
        if index == len(keys):
            return True
        for option in options[keys[index]]:
            if visits >= budget:
                break
            visits += 1
            points = option.escape_path
            if any(point in occupied and occupied[point] != option.net_id for point in points):
                continue
            claims = [point for point in points if point not in occupied]
            for point in claims:
                occupied[point] = option.net_id
            chosen.append(option)
            if search(index + 1):
                return True
            chosen.pop()
            for point in claims:
                del occupied[point]
        return False

    if search(0):
        return tuple(chosen), visits, None
    return (), visits, "ROUTING_BUDGET_EXHAUSTED" if visits >= budget else "ACCESS_CONFLICT"
