"""Central precedence, migration and usage tracking for layout config."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Mapping

from .tc_layout_config import (
    GeometryOptions,
    HierarchyOptions,
    LayoutConfig,
    LayoutWeights,
    PhaseTimeBudgets,
    PlacementOptions,
    RoutingWeights,
    TopologyOptions,
    load_json_config,
)


_INTENT = {
    "objective": {"readable", "balanced", "compact"},
    "organization": {"adaptive", "flat", "hierarchical"},
    "signal_organization": {"adaptive", "component_driven", "backbone_driven"},
    "effort": {"fast", "normal", "thorough"},
}

_EFFORT_PRESETS = {
    "fast": {
        "placement": {
            "local_search_radius": 12,
            "candidate_limit": 16,
            "frontier_limit": 2,
            "constructive_beam_width": 2,
            "constructive_candidate_limit": 16,
        },
        "topology": {
            "skeleton_access_limit": 8,
            "skeleton_candidate_limit": 16,
            "flat_leaf_component_limit": 64,
        },
        "optimization": {
            "layout_feedback_iterations": 1,
            "local_refinement_iterations": 1,
            "crossing_sweeps": 3,
            "constructive_expansion_budget": 8000,
            "topology_expansion_budget": 6000,
            "routing_search_budget": 12000,
        },
    },
    "normal": {
        "placement": {
            "local_search_radius": 22,
            "candidate_limit": 32,
            "frontier_limit": 3,
            "constructive_beam_width": 4,
            "constructive_candidate_limit": 32,
        },
        "topology": {
            "skeleton_access_limit": 12,
            "skeleton_candidate_limit": 24,
            "flat_leaf_component_limit": 96,
        },
        "optimization": {
            "layout_feedback_iterations": 3,
            "local_refinement_iterations": 3,
            "crossing_sweeps": 6,
            "constructive_expansion_budget": 20000,
            "topology_expansion_budget": 12000,
            "routing_search_budget": 24000,
        },
    },
    "thorough": {
        "placement": {
            "local_search_radius": 36,
            "candidate_limit": 48,
            "frontier_limit": 4,
            "constructive_beam_width": 6,
            "constructive_candidate_limit": 48,
        },
        "topology": {
            "skeleton_access_limit": 20,
            "skeleton_candidate_limit": 40,
            "flat_leaf_component_limit": 128,
        },
        "optimization": {
            "layout_feedback_iterations": 5,
            "local_refinement_iterations": 5,
            "crossing_sweeps": 10,
            "constructive_expansion_budget": 40000,
            "topology_expansion_budget": 24000,
            "routing_search_budget": 48000,
        },
    },
}


@dataclass
class ConfigUsage:
    used: set[str] | None = None

    def __post_init__(self):
        if self.used is None:
            self.used = set()

    def mark(self, *paths: str) -> None:
        self.used.update(paths)

    def snapshot(self) -> frozenset[str]:
        return frozenset(self.used or ())


@dataclass(frozen=True)
class ResolvedConfig:
    config: LayoutConfig
    sources: dict[str, str]
    migration: tuple[dict[str, Any], ...] = ()
    usage: ConfigUsage = field(default_factory=ConfigUsage)

    def debug_dict(self, *, layout_mode: str) -> dict[str, Any]:
        used = self.usage.snapshot()
        explicit = {
            path for path, source in self.sources.items()
            if source.startswith(("json:", "cli:"))
        }
        return {
            "layout_mode": layout_mode,
            "config": self.config.to_dict(),
            "sources": dict(sorted(self.sources.items())),
            "migration": list(self.migration),
            "used": sorted(used),
            "unused": sorted(explicit - used),
        }


class ConfigResolver:
    """Resolve defaults, effort presets, JSON and explicit CLI overrides."""

    @classmethod
    def resolve(
        cls,
        *,
        mode: str,
        json_path: str | Path | None = None,
        cli_overrides: Mapping[str, Any] | None = None,
    ) -> ResolvedConfig:
        if mode not in {"semantic", "constructive", "topology", "channels", "maze", "auto", "pcl", "blackbox", "blackbox-extreme"}:
            raise ValueError(f"Unknown layout mode: {mode}")
        cli = {
            key: value for key, value in (cli_overrides or {}).items()
            if value is not None
        }
        unknown_cli = set(cli) - set(_INTENT) - {"seed", "layout_style"}
        if unknown_cli:
            raise ValueError(f"Unknown CLI config override: {sorted(unknown_cli)[0]}")

        config = LayoutConfig()
        if mode in {"auto", "topology"}:
            config = replace(
                config,
                geometry=replace(config.geometry, adaptive_space=True),
            )
        sources = _default_sources(mode)
        migration: list[dict[str, Any]] = []
        document = load_json_config(json_path) if json_path is not None else {}
        legacy = json_path is not None and "schema_version" not in document
        if not legacy and ({"layout", "routing"} & set(document)):
            raise ValueError("cannot mix legacy layout/routing with schema_version 2")

        active_effort = (
            cli.get("effort")
            or document.get("effort")
            or config.effort
        )
        if active_effort not in _INTENT["effort"]:
            raise ValueError(f"Unknown effort: {active_effort}")
        config = _apply_effort(config, active_effort)
        sources["effort"] = (
            "cli:effort" if "effort" in cli
            else "json:effort" if "effort" in document
            else f"effort:{active_effort}"
        )
        _mark_preset_sources(sources, active_effort, f"effort:{active_effort}")

        if legacy:
            config, migration = _apply_legacy(config, document, sources)
        elif document:
            config = _apply_new(config, document, sources)

        if "layout_style" in cli:
            config = _apply_legacy_style(
                config, cli["layout_style"], sources, "cli:layout-style"
            )
        # JSON may contain its own effort name. Preserve explicit nested
        # overrides while keeping the selected preset and dispatch in sync.
        config = replace(config, effort=active_effort)
        for name in ("objective", "organization", "signal_organization"):
            if name in cli:
                if cli[name] not in _INTENT[name]:
                    raise ValueError(f"Unknown {name}: {cli[name]}")
                config = replace(config, **{name: cli[name]})
                sources[name] = f"cli:{name}"
        if "seed" in cli:
            config = replace(
                config,
                optimization=replace(config.optimization, seed=int(cli["seed"])),
            )
            sources["optimization.seed"] = "cli:layout-seed"
        routing = replace(
            config.optimization.routing,
            wire_spacing=config.geometry.wire_clearance,
            ripup_iterations=config.optimization.routing_ripup_iterations,
            search_budget=config.optimization.routing_search_budget,
        )
        config = replace(
            config,
            optimization=replace(config.optimization, routing=routing),
            routing=routing,
        )
        config = LayoutConfig(**{
            item.name: getattr(config, item.name) for item in fields(LayoutConfig)
        })
        return ResolvedConfig(config, sources, tuple(migration), ConfigUsage())

    @classmethod
    def record_mode_usage(cls, resolved: ResolvedConfig, mode: str) -> None:
        """Record fields whose owning subsystem is active for this layout mode."""
        paths = {
            "objective", "organization", "signal_organization", "effort",
        }
        for section in ("geometry", "placement", "hierarchy"):
            paths.update(
                f"{section}.{item.name}"
                for item in fields(getattr(resolved.config, section))
            )
        for item in fields(resolved.config.optimization):
            if item.name in {"phase_time_budgets_seconds", "layout_weights", "routing"}:
                continue
            paths.add(f"optimization.{item.name}")
        paths.update(
            f"optimization.phase_time_budgets_seconds.{item.name}"
            for item in fields(resolved.config.optimization.phase_time_budgets_seconds)
        )
        paths.update(
            f"optimization.layout_weights.{item.name}"
            for item in fields(resolved.config.optimization.layout_weights)
        )
        paths.update(
            f"optimization.routing.{item.name}"
            for item in fields(resolved.config.routing)
            if item.name != "weights"
        )
        paths.update(
            f"optimization.routing.weights.{item.name}"
            for item in fields(resolved.config.routing.weights)
        )
        if mode in {"auto", "topology"}:
            paths.update(
                f"topology.{item.name}"
                for item in fields(resolved.config.topology)
            )
        else:
            # Semantic/constructive use the bridge view, not topology analysis.
            paths.discard("signal_organization")
        resolved.usage.mark(*paths)


def _default_sources(mode: str) -> dict[str, str]:
    result = {
        name: f"default:{mode}" for name in (
            "objective", "organization", "signal_organization", "effort",
        )
    }
    config = LayoutConfig()
    for section in ("geometry", "placement", "topology", "hierarchy"):
        for item in fields(getattr(config, section)):
            result[f"{section}.{item.name}"] = f"default:{mode}"
    for item in fields(config.optimization):
        if item.name in {"phase_time_budgets_seconds", "layout_weights", "routing"}:
            continue
        result[f"optimization.{item.name}"] = f"default:{mode}"
    for item in fields(config.optimization.phase_time_budgets_seconds):
        result[f"optimization.phase_time_budgets_seconds.{item.name}"] = f"default:{mode}"
    for item in fields(config.optimization.layout_weights):
        result[f"optimization.layout_weights.{item.name}"] = f"default:{mode}"
    for item in fields(config.routing):
        if item.name == "weights":
            continue
        result[f"optimization.routing.{item.name}"] = f"default:{mode}"
    for item in fields(config.routing.weights):
        result[f"optimization.routing.weights.{item.name}"] = f"default:{mode}"
    return result


def _apply_effort(config: LayoutConfig, effort: str) -> LayoutConfig:
    preset = _EFFORT_PRESETS[effort]
    placement = replace(config.placement, **preset["placement"])
    topology = replace(config.topology, **preset["topology"])
    optimization = replace(config.optimization, **preset["optimization"])
    return replace(
        config,
        effort=effort,
        placement=placement,
        topology=topology,
        optimization=optimization,
    )


def _mark_preset_sources(sources: dict[str, str], effort: str, source: str) -> None:
    for section, values in _EFFORT_PRESETS[effort].items():
        for name in values:
            sources[f"{section}.{name}"] = source


def _apply_legacy(
    config: LayoutConfig, document: dict[str, Any], sources: dict[str, str],
) -> tuple[LayoutConfig, list[dict[str, Any]]]:
    unknown = set(document) - {"layout", "routing"}
    if unknown:
        raise ValueError(f"unknown legacy config field: {sorted(unknown)[0]}")
    layout = document.get("layout", {})
    routing = document.get("routing", {})
    if not isinstance(layout, dict) or not isinstance(routing, dict):
        raise ValueError("legacy layout and routing must be objects")
    config = replace(
        config,
        geometry=replace(config.geometry, adaptive_space=False),
    )
    sources["geometry.adaptive_space"] = "legacy:fixed-spacing"
    allowed_layout = {
        "style", "component_spacing", "layer_spacing", "module_spacing",
        "pin_clearance", "preserve_hierarchy", "align_repeated_components",
        "crossing_sweeps", "placement_iterations", "layout_feedback_iterations",
        "seed",
    }
    allowed_routing = {"wire_spacing", "ripup_iterations", "search_budget", "weights"}
    if unknown := set(layout) - allowed_layout:
        raise ValueError(f"unknown layout field: {sorted(unknown)[0]}")
    if unknown := set(routing) - allowed_routing:
        raise ValueError(f"unknown routing field: {sorted(unknown)[0]}")
    migration = [{
        "legacy": "legacy schema",
        "value": True,
        "mapped_to": ["geometry.adaptive_space"],
        "reason": "preserve fixed legacy spacing behavior",
    }]

    if "style" in layout:
        config = _apply_legacy_style(
            config, layout["style"], sources, "json:legacy.layout.style"
        )
        migration.append({
            "legacy": "layout.style",
            "value": layout["style"],
            "mapped_to": ["objective", "organization"],
        })
    mapping = {
        "component_spacing": ("geometry", "preferred_component_gap",
                              "geometry.preferred_component_gap"),
        "layer_spacing": ("geometry", "preferred_layer_gap",
                          "geometry.preferred_layer_gap"),
        "module_spacing": ("geometry", "preferred_module_gap",
                           "geometry.preferred_module_gap"),
        "pin_clearance": ("geometry", "pin_clearance", "geometry.pin_clearance"),
        "preserve_hierarchy": ("hierarchy", "preserve", "hierarchy.preserve"),
        "align_repeated_components": (
            "hierarchy", "align_repeated_components",
            "hierarchy.align_repeated_components",
        ),
        "crossing_sweeps": ("optimization", "crossing_sweeps",
                            "optimization.crossing_sweeps"),
        "placement_iterations": (
            "optimization", "local_refinement_iterations",
            "optimization.local_refinement_iterations",
        ),
        "layout_feedback_iterations": (
            "optimization", "layout_feedback_iterations",
            "optimization.layout_feedback_iterations",
        ),
        "seed": ("optimization", "seed", "optimization.seed"),
    }
    for old, (section, name, path) in mapping.items():
        if old not in layout:
            continue
        config = _replace_section(config, section, {name: layout[old]})
        sources[path] = f"json:legacy.layout.{old}"
        mapped = [path]
        if old == "component_spacing":
            radius = 2 * (
                int(layout["component_spacing"])
                + int(layout.get("pin_clearance", 1)) + 6
            )
            config = _replace_section(
                config, "placement", {"local_search_radius": radius}
            )
            mapped.append("placement.local_search_radius")
            sources["placement.local_search_radius"] = (
                f"json:legacy.layout.{old}"
            )
        elif old == "layer_spacing":
            config = _replace_section(config, "geometry", {
                "minimum_layer_gap": max(0, int(layout[old])),
            })
            mapped.insert(0, "geometry.minimum_layer_gap")
            sources["geometry.minimum_layer_gap"] = f"json:legacy.layout.{old}"
        elif old == "module_spacing":
            config = _replace_section(config, "geometry", {
                "minimum_module_gap": max(0, int(layout[old])),
            })
            mapped.insert(0, "geometry.minimum_module_gap")
            sources["geometry.minimum_module_gap"] = f"json:legacy.layout.{old}"
        elif old == "placement_iterations":
            config = _replace_section(config, "placement", {
                "candidate_limit": int(layout[old]),
                "local_search_radius": 2 * (
                    int(layout.get("component_spacing", 4))
                    + int(layout.get("pin_clearance", 1)) + 6
                ),
            })
            mapped.extend((
                "placement.candidate_limit", "placement.local_search_radius",
            ))
            sources["placement.candidate_limit"] = f"json:legacy.layout.{old}"
            sources["placement.local_search_radius"] = f"json:legacy.layout.{old}"
        migration.append({
            "legacy": f"layout.{old}", "value": layout[old],
            "mapped_to": mapped,
        })

    if "wire_spacing" in routing:
        value = routing["wire_spacing"]
        config = replace(
            config,
            geometry=replace(config.geometry, wire_clearance=value),
            optimization=replace(
                config.optimization,
                routing=replace(config.optimization.routing, wire_spacing=value),
            ),
            routing=replace(config.routing, wire_spacing=value),
        )
        sources["geometry.wire_clearance"] = "json:legacy.routing.wire_spacing"
        sources["optimization.routing.wire_spacing"] = (
            "json:legacy.routing.wire_spacing"
        )
        migration.append({
            "legacy": "routing.wire_spacing", "value": value,
            "mapped_to": [
                "geometry.wire_clearance", "optimization.routing.wire_spacing",
            ],
        })
    if "ripup_iterations" in routing:
        value = routing["ripup_iterations"]
        config = replace(
            config,
            optimization=replace(
                config.optimization, routing_ripup_iterations=value,
                routing=replace(config.optimization.routing, ripup_iterations=value),
            ),
            routing=replace(config.routing, ripup_iterations=value),
        )
        sources["optimization.routing_ripup_iterations"] = (
            "json:legacy.routing.ripup_iterations"
        )
        migration.append({
            "legacy": "routing.ripup_iterations", "value": value,
            "mapped_to": ["optimization.routing_ripup_iterations"],
        })
    if "search_budget" in routing:
        value = routing["search_budget"]
        config = _replace_section(
            config, "optimization", {"routing_search_budget": value}
        )
        config = replace(
            config,
            optimization=replace(
                config.optimization,
                routing=replace(config.optimization.routing, search_budget=value),
            ),
            routing=replace(config.routing, search_budget=value),
        )
        sources["optimization.routing_search_budget"] = (
            "json:legacy.routing.search_budget"
        )
        migration.append({
            "legacy": "routing.search_budget", "value": value,
            "mapped_to": ["optimization.routing_search_budget"],
        })
    if "weights" in routing:
        weights = _construct(RoutingWeights, routing["weights"], "routing.weights")
        config = replace(
            config,
            optimization=replace(
                config.optimization,
                routing=replace(config.optimization.routing, weights=weights),
            ),
            routing=replace(config.routing, weights=weights),
        )
        for item in fields(weights):
            sources[f"optimization.routing.weights.{item.name}"] = (
                "json:legacy.routing.weights"
            )
        migration.append({
            "legacy": "routing.weights", "value": asdict(weights),
            "mapped_to": ["optimization.routing.weights"],
        })
    return config, migration


def _apply_legacy_style(
    config: LayoutConfig, style: str, sources: dict[str, str], source: str,
) -> LayoutConfig:
    if style == "hierarchical":
        result = replace(config, objective="readable", organization="hierarchical")
    elif style == "compact":
        result = replace(config, objective="compact", organization="flat")
    elif style == "readable":
        result = replace(config, objective="readable", organization="flat")
    else:
        raise ValueError(f"Unknown layout style: {style}")
    sources["objective"] = source
    sources["organization"] = source
    return result


def _apply_new(
    config: LayoutConfig, document: dict[str, Any], sources: dict[str, str],
) -> LayoutConfig:
    allowed_top = {
        "schema_version", "objective", "organization", "signal_organization",
        "effort", "geometry", "placement", "topology", "hierarchy", "optimization",
    }
    if unknown := set(document) - allowed_top:
        raise ValueError(f"unknown config field: {sorted(unknown)[0]}")
    if document.get("schema_version") != 2:
        raise ValueError("schema_version must be 2")
    for name in _INTENT:
        if name in document:
            if document[name] not in _INTENT[name]:
                raise ValueError(f"Unknown {name}: {document[name]}")
            config = replace(config, **{name: document[name]})
            sources[name] = f"json:{name}"
    config = _apply_section(
        config, "geometry", GeometryOptions, document.get("geometry", {}), sources
    )
    config = _apply_section(
        config, "placement", PlacementOptions, document.get("placement", {}), sources
    )
    config = _apply_section(
        config, "topology", TopologyOptions, document.get("topology", {}), sources
    )
    config = _apply_section(
        config, "hierarchy", HierarchyOptions, document.get("hierarchy", {}), sources
    )
    optimization = document.get("optimization", {})
    if not isinstance(optimization, dict):
        raise ValueError("optimization must be an object")
    allowed_optimization = {
        "seed", "layout_feedback_iterations", "local_refinement_iterations",
        "crossing_sweeps", "constructive_expansion_budget",
        "topology_expansion_budget", "routing_search_budget",
        "routing_ripup_iterations", "phase_time_budgets_seconds",
        "layout_weights", "routing",
    }
    if unknown := set(optimization) - allowed_optimization:
        raise ValueError(f"unknown optimization field: {sorted(unknown)[0]}")
    scalar = {
        key: value for key, value in optimization.items()
        if key not in {"phase_time_budgets_seconds", "layout_weights", "routing"}
    }
    config = _replace_section(config, "optimization", scalar)
    for key in scalar:
        sources[f"optimization.{key}"] = f"json:optimization.{key}"
    if "phase_time_budgets_seconds" in optimization:
        budgets = _construct(
            PhaseTimeBudgets, optimization["phase_time_budgets_seconds"],
            "optimization.phase_time_budgets_seconds",
        )
        config = replace(
            config,
            optimization=replace(config.optimization, phase_time_budgets_seconds=budgets),
        )
        for item in fields(budgets):
            sources[f"optimization.phase_time_budgets_seconds.{item.name}"] = (
                "json:optimization.phase_time_budgets_seconds"
            )
    if "layout_weights" in optimization:
        weights = _construct(
            LayoutWeights, optimization["layout_weights"],
            "optimization.layout_weights",
        )
        config = replace(
            config, optimization=replace(config.optimization, layout_weights=weights)
        )
        for item in fields(weights):
            sources[f"optimization.layout_weights.{item.name}"] = (
                "json:optimization.layout_weights"
            )
    if "routing" in optimization:
        routing_doc = optimization["routing"]
        if not isinstance(routing_doc, dict):
            raise ValueError("optimization.routing must be an object")
        unknown = set(routing_doc) - {"weights"}
        if unknown:
            raise ValueError(
                f"unknown optimization.routing field: {sorted(unknown)[0]}"
            )
        if "weights" in routing_doc:
            weights = _construct(
                RoutingWeights, routing_doc["weights"],
                "optimization.routing.weights",
            )
            config = replace(
                config,
                optimization=replace(
                    config.optimization,
                    routing=replace(config.optimization.routing, weights=weights),
                ),
                routing=replace(config.routing, weights=weights),
            )
            for item in fields(weights):
                sources[f"optimization.routing.weights.{item.name}"] = (
                    "json:optimization.routing.weights"
                )
    return config


def _apply_section(
    config: LayoutConfig,
    section: str,
    cls: type,
    values: object,
    sources: dict[str, str],
) -> LayoutConfig:
    if not isinstance(values, dict):
        raise ValueError(f"{section} must be an object")
    allowed = {item.name for item in fields(cls)}
    if unknown := set(values) - allowed:
        raise ValueError(f"unknown {section} field: {sorted(unknown)[0]}")
    current = getattr(config, section)
    updated = replace(current, **values)
    for key in values:
        sources[f"{section}.{key}"] = f"json:{section}.{key}"
    return replace(config, **{section: updated})


def _replace_section(config: LayoutConfig, section: str, values: dict[str, Any]) -> LayoutConfig:
    current = getattr(config, section)
    return replace(config, **{section: replace(current, **values)})


def _construct(cls: type, values: object, label: str):
    if not isinstance(values, dict):
        raise ValueError(f"{label} must be an object")
    allowed = {item.name for item in fields(cls)}
    if unknown := set(values) - allowed:
        raise ValueError(f"unknown {label} field: {sorted(unknown)[0]}")
    return cls(**values)
