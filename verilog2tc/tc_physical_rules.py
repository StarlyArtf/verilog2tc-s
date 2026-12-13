"""Non-configurable physical lower bounds for layout requests."""

from dataclasses import dataclass


@dataclass(frozen=True)
class PhysicalRules:
    """TC grid minimums; footprint and wire validators stay authoritative."""

    component_gap: int = 1
    wire_clearance: int = 1
    pin_access: int = 1
    io_cell_size: int = 8

    def minimum_component_gap(self, requested: int) -> int:
        return max(self.component_gap, int(requested))

    def minimum_wire_clearance(self, requested: int) -> int:
        return max(self.wire_clearance, int(requested))

    def minimum_pin_access(self, requested: int) -> int:
        return max(self.pin_access, int(requested))
