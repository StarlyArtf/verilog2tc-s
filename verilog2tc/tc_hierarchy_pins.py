"""Public Foundry interfaces for preserved and automatically partitioned designs."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from statistics import median

from .tc_pin_constraints import OPTIONS
from .tc_pin_map import DIRECTIONS, board_pins, read_pins, validate_pins


@dataclass
class HierarchyPins:
    top: dict | None = None
    modules: dict = field(default_factory=dict)
    mode: str | None = None
    policy: str = "strict"

    @classmethod
    def load(cls, path, definitions, *, mode=None, policy="strict"):
        data = read_pins(path) if path else None
        modules = {}
        if (isinstance(data, dict) and "modules" in data
                and isinstance(data["modules"], dict)
                and not isinstance(data["modules"].get("direction"), str)):
            if data.keys() - {"top", "modules"}:
                raise ValueError("Expected top and modules in hierarchical pin file")
            modules = dict(data["modules"])
            data = data.get("top")
        for item in definitions:
            key, sep, filename = item.partition("=")
            if not sep or not key or not filename:
                raise ValueError("--module-pins expects MODULE=FILE")
            if key in modules:
                raise ValueError(f"Duplicate pin definition for {key!r}")
            modules[key] = read_pins(filename)
        if any(not isinstance(pins, dict) for pins in modules.values()):
            raise ValueError("Each module pin definition must be an object")
        return cls(data, modules, mode, policy)

    def resolve(self, graph, children, *, root, architecture=False):
        specs = self.top if root else self.modules.get(graph.name)
        if specs is None:
            return None
        if architecture:
            raise ValueError("Architecture tops have no Foundry pins. Supply only child definitions.")
        internal = {label for _, inst in children for label in inst.proxies.values()}
        try:
            return validate_pins(specs, graph, mode=self.mode, policy=self.policy, exclude=internal)
        except ValueError as error:
            raise ValueError(f"{graph.name}: {error}") from error

    def check_keys(self, built, top):
        unknown = self.modules.keys() - (built.keys() - {top})
        if unknown:
            raise ValueError(f"Unknown child pin definitions: {sorted(unknown)}")


def exported_pins(board, requested):
    pins = board_pins(board)
    for name, spec in (requested or {}).items():
        pins[name].update({key: spec[key] for key in OPTIONS if key in spec})
    return pins


def parent_sides(prepared, partitions):
    """Vote by physical proxy direction across instances of the same definition."""
    debug = prepared[2]
    components = debug.get("interface_board", debug["logical_board"])["components"]
    positions = {c["user_label"]: c["pos"] for c in components if c["kind"] in DIRECTIONS}
    votes = defaultdict(Counter)
    for part in partitions:
        points = {name: positions[proxy] for name, proxy in part.proxies.items()}
        if not points:
            continue
        mx, my = (median(p[axis] for p in points.values()) for axis in (0, 1))
        for name, (x, y) in points.items():
            dx, dy = x-mx, y-my
            if dx or dy:
                if abs(dx) >= abs(dy):
                    side = "left" if dx < 0 else "right"
                else:
                    side = "top" if dy < 0 else "bottom"
                votes[name][side] += 1
    result = {}
    for node in partitions[0].graph.nodes:
        if node["kind"] not in DIRECTIONS:
            continue
        name, direction = node["label"], DIRECTIONS[node["kind"]]
        preferred = "left" if direction == "input" else "right"
        side = min(votes[name], key=lambda s: (-votes[name][s], s != preferred, s), default=preferred)
        result[name] = dict(direction=direction, bits=node["bits"], mode="auto", side=side)
    return result
