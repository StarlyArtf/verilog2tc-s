"""Validated layout intent, physical preferences and internal routing costs."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
import json
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class GeometryOptions:
    """Preferred geometry. Physical legality remains authoritative."""

    minimum_component_gap: int = 0
    preferred_component_gap: int = 4
    minimum_layer_gap: int = 1
    preferred_layer_gap: int = 3
    minimum_module_gap: int = 1
    preferred_module_gap: int = 8
    pin_clearance: int = 1
    wire_clearance: int = 1
    adaptive_space: bool = False


@dataclass(frozen=True)
class PlacementOptions:
    """Candidate generation, local movement and constructive search."""

    local_search_radius: int = 22
    candidate_limit: int = 32
    frontier_limit: int = 3
    constructive_beam_width: int = 4
    constructive_candidate_limit: int = 32
    allow_rotations: bool = True
    pin_alignment: bool = True
    skeleton_attachment: bool = True
    gap_search: bool = True


@dataclass(frozen=True)
class TopologyOptions:
    """Network classification and skeleton organization."""

    consumer_similarity_threshold: float = 0.75
    skeleton_strategy: str = "adaptive"
    skeleton_pitch: int = 8
    skeleton_access_limit: int = 12
    skeleton_candidate_limit: int = 24
    flat_leaf_component_limit: int = 96


@dataclass(frozen=True)
class HierarchyOptions:
    """Physical partition, Macro and recursive-layout strategy."""

    preserve: bool = True
    align_repeated_components: bool = True
    macro_variant_limit: int = 4
    local_fallback: bool = True


@dataclass(frozen=True)
class LayoutWeights:
    area: int = 1
    wire_length: int = 1
    bend: int = 12
    crossing: int = 30
    pin_alignment: int = 3


@dataclass(frozen=True)
class PhaseTimeBudgets:
    placement: float = 0.0
    routing: float = 0.0
    refinement: float = 0.0

    def __getitem__(self, key: str) -> float:
        if key not in {"placement", "routing", "refinement"}:
            raise KeyError(key)
        return getattr(self, key)


@dataclass(frozen=True)
class RoutingWeights:
    length: int = 1
    bend: int = 12
    crossing: int = 30
    congestion: int = 8
    reverse_direction: int = 10
    channel_deviation: int = 6
    low_clearance: int = 4
    zigzag: int = 15


@dataclass(frozen=True)
class RoutingOptions:
    """Internal MazeRouter settings; never used as layout quality weights."""

    wire_spacing: int = 1
    ripup_iterations: int = 4
    search_budget: int = 24000
    weights: RoutingWeights = field(default_factory=RoutingWeights)


@dataclass(frozen=True)
class OptimizationOptions:
    seed: int = 20261210
    layout_feedback_iterations: int = 3
    local_refinement_iterations: int = 3
    crossing_sweeps: int = 6
    constructive_expansion_budget: int = 20000
    topology_expansion_budget: int = 12000
    routing_search_budget: int = 24000
    routing_ripup_iterations: int = 4
    phase_time_budgets_seconds: PhaseTimeBudgets = field(default_factory=PhaseTimeBudgets)
    layout_weights: LayoutWeights = field(default_factory=LayoutWeights)
    routing: RoutingOptions = field(default_factory=RoutingOptions)


@dataclass(frozen=True)
class LayoutOptions:
    """Deprecated compatibility view consumed by the legacy layout pipeline."""

    style: str = "readable"
    component_spacing: int = 4
    layer_spacing: int = 3
    module_spacing: int = 8
    pin_clearance: int = 1
    preserve_hierarchy: bool = True
    align_repeated_components: bool = True
    crossing_sweeps: int = 6
    placement_iterations: int = 3
    layout_feedback_iterations: int = 3
    seed: int = 20261210


@dataclass(frozen=True)
class LayoutConfig:
    schema_version: int = 2
    objective: str = "readable"
    organization: str = "adaptive"
    signal_organization: str = "adaptive"
    effort: str = "normal"
    geometry: GeometryOptions = field(default_factory=GeometryOptions)
    placement: PlacementOptions = field(default_factory=PlacementOptions)
    topology: TopologyOptions = field(default_factory=TopologyOptions)
    hierarchy: HierarchyOptions = field(default_factory=HierarchyOptions)
    optimization: OptimizationOptions = field(default_factory=OptimizationOptions)
    routing: RoutingOptions = field(default_factory=RoutingOptions)
    # Set per exported file, never inherited by Foundry children of an architecture.
    canvas_target: str = "foundry"

    def __post_init__(self):
        if self.schema_version != 2:
            raise ValueError("schema_version must be 2")
        if self.objective not in {"readable", "balanced", "compact"}:
            raise ValueError(f"Unknown objective: {self.objective}")
        if self.organization not in {"adaptive", "flat", "hierarchical"}:
            raise ValueError(f"Unknown organization: {self.organization}")
        if self.signal_organization not in {
            "adaptive", "component_driven", "backbone_driven",
        }:
            raise ValueError(
                f"Unknown signal_organization: {self.signal_organization}"
            )
        if self.effort not in {"fast", "normal", "thorough"}:
            raise ValueError(f"Unknown effort: {self.effort}")

        _validate_ints(self.geometry, {
            "minimum_component_gap": (0, 256),
            "preferred_component_gap": (0, 256),
            "minimum_layer_gap": (0, 256),
            "preferred_layer_gap": (1, 256),
            "minimum_module_gap": (0, 256),
            "preferred_module_gap": (0, 256),
            "pin_clearance": (1, 64),
            "wire_clearance": (1, 32),
        })
        _validate_ints(self.placement, {
            "local_search_radius": (2, 512),
            "candidate_limit": (1, 512),
            "frontier_limit": (1, 64),
            "constructive_beam_width": (1, 64),
            "constructive_candidate_limit": (1, 512),
        })
        if not isinstance(self.topology.consumer_similarity_threshold, (int, float)):
            raise ValueError("consumer_similarity_threshold must be numeric")
        if not 0 <= self.topology.consumer_similarity_threshold <= 1:
            raise ValueError("consumer_similarity_threshold must be in [0, 1]")
        if self.topology.skeleton_strategy not in {
            "adaptive", "component_driven", "backbone_driven",
        }:
            raise ValueError(
                f"Unknown skeleton_strategy: {self.topology.skeleton_strategy}"
            )
        _validate_ints(self.topology, {
            "skeleton_pitch": (8, 256),
            "skeleton_access_limit": (1, 128),
            "skeleton_candidate_limit": (1, 512),
            "flat_leaf_component_limit": (1, 100000),
        })
        _validate_ints(self.hierarchy, {
            "macro_variant_limit": (1, 64),
        })
        _validate_ints(self.optimization, {
            "seed": (0, (1 << 64) - 1),
            "layout_feedback_iterations": (1, 32),
            "local_refinement_iterations": (0, 64),
            "crossing_sweeps": (0, 64),
            "constructive_expansion_budget": (1, 1_000_000),
            "topology_expansion_budget": (1, 1_000_000),
            "routing_search_budget": (1, 1_000_000),
            "routing_ripup_iterations": (0, 64),
        })
        _validate_ints(self.optimization.layout_weights, {
            "area": (0, 10000),
            "wire_length": (0, 10000),
            "bend": (0, 10000),
            "crossing": (0, 10000),
            "pin_alignment": (0, 10000),
        })
        _validate_ints(self.routing, {
            "wire_spacing": (1, 32),
            "ripup_iterations": (0, 64),
            "search_budget": (1, 1_000_000),
        })
        _validate_ints(self.routing.weights, {
            "length": (1, 10000),
            "bend": (0, 10000),
            "crossing": (0, 10000),
            "congestion": (0, 10000),
            "reverse_direction": (0, 10000),
            "channel_deviation": (0, 10000),
            "low_clearance": (0, 10000),
            "zigzag": (0, 10000),
        })
        for name, value in asdict(self.optimization.phase_time_budgets_seconds).items():
            if type(value) not in (int, float) or not 0 <= value <= 86400:
                raise ValueError(
                    f"phase_time_budgets_seconds.{name} must be in [0, 86400]"
                )
        _validate_bools(self.geometry, ("adaptive_space",))
        _validate_bools(self.placement, (
            "allow_rotations", "pin_alignment", "skeleton_attachment", "gap_search",
        ))
        _validate_bools(self.hierarchy, (
            "preserve", "align_repeated_components", "local_fallback",
        ))
        if self.geometry.minimum_component_gap > self.geometry.preferred_component_gap:
            raise ValueError("minimum_component_gap cannot exceed preferred_component_gap")
        if self.geometry.minimum_layer_gap > self.geometry.preferred_layer_gap:
            raise ValueError("minimum_layer_gap cannot exceed preferred_layer_gap")
        if self.geometry.minimum_module_gap > self.geometry.preferred_module_gap:
            raise ValueError("minimum_module_gap cannot exceed preferred_module_gap")

    @property
    def layout(self) -> LayoutOptions:
        """Deprecated bridge for the existing semantic/channel pipeline."""
        style = "hierarchical" if self.organization == "hierarchical" else self.objective
        if style == "balanced":
            style = "readable"
        return LayoutOptions(
            style=style,
            component_spacing=self.geometry.preferred_component_gap,
            layer_spacing=self.geometry.preferred_layer_gap,
            module_spacing=self.geometry.preferred_module_gap,
            pin_clearance=self.geometry.pin_clearance,
            preserve_hierarchy=self.hierarchy.preserve,
            align_repeated_components=self.hierarchy.align_repeated_components,
            crossing_sweeps=self.optimization.crossing_sweeps,
            placement_iterations=self.optimization.local_refinement_iterations,
            layout_feedback_iterations=self.optimization.layout_feedback_iterations,
            seed=self.optimization.seed,
        )

    @classmethod
    def from_file(cls, path: str) -> "LayoutConfig":
        from .tc_config_resolver import ConfigResolver

        return ConfigResolver.resolve(mode="semantic", json_path=path).config

    def override(self, *, style: str | None = None, seed: int | None = None) -> "LayoutConfig":
        changes = {}
        if seed is not None:
            changes["optimization"] = replace(self.optimization, seed=seed)
        if style is not None:
            if style == "hierarchical":
                changes.update(objective="readable", organization="hierarchical")
            elif style == "compact":
                changes.update(objective="compact", organization="flat")
            elif style == "readable":
                changes.update(objective="readable", organization="flat")
            elif style in {"balanced", "adaptive"}:
                changes.update(objective="balanced", organization="adaptive")
            else:
                raise ValueError(f"Unknown layout style: {style}")
        return replace(self, **changes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "objective": self.objective,
            "organization": self.organization,
            "signal_organization": self.signal_organization,
            "effort": self.effort,
            "geometry": asdict(self.geometry),
            "placement": asdict(self.placement),
            "topology": asdict(self.topology),
            "hierarchy": asdict(self.hierarchy),
            "optimization": {
                **{
                    key: value for key, value in asdict(self.optimization).items()
                    if key not in {"phase_time_budgets_seconds", "layout_weights", "routing"}
                },
                "phase_time_budgets_seconds": asdict(
                    self.optimization.phase_time_budgets_seconds
                ),
                "layout_weights": asdict(self.optimization.layout_weights),
                "routing": asdict(self.optimization.routing),
            },
        }


def _validate_ints(value: object, limits: dict[str, tuple[int, int]]) -> None:
    for name, (low, high) in limits.items():
        item = getattr(value, name)
        if type(item) is not int or not low <= item <= high:
            raise ValueError(f"{name} must be an integer in [{low}, {high}]")


def _validate_bools(value: object, names: tuple[str, ...]) -> None:
    for name in names:
        if type(getattr(value, name)) is not bool:
            raise ValueError(f"{name} must be a JSON boolean")


def load_json_config(path: str | Path) -> dict[str, Any]:
    with Path(path).open(encoding="utf-8-sig") as file:
        value = json.load(file)
    if not isinstance(value, dict):
        raise ValueError("Layout config must be a JSON object")
    return value
