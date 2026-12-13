"""Deterministic single-variable configuration experiments."""

from dataclasses import replace

from .tc_layout_config import LayoutConfig


def build_sensitivity_variants(base: LayoutConfig) -> dict[str, LayoutConfig]:
    """Return one-control-at-a-time variants with all unrelated values fixed."""
    return {
        "component_gap_1": replace(
            base,
            geometry=replace(base.geometry, preferred_component_gap=1),
        ),
        "component_gap_8": replace(
            base,
            geometry=replace(base.geometry, preferred_component_gap=8),
        ),
        "search_radius_8": replace(
            base,
            placement=replace(base.placement, local_search_radius=8),
        ),
        "search_radius_32": replace(
            base,
            placement=replace(base.placement, local_search_radius=32),
        ),
        "skeleton_component_driven": replace(
            base,
            signal_organization="component_driven",
        ),
        "skeleton_backbone_driven": replace(
            base,
            signal_organization="backbone_driven",
        ),
        "feedback_1": replace(
            base,
            optimization=replace(
                base.optimization, layout_feedback_iterations=1
            ),
        ),
        "feedback_5": replace(
            base,
            optimization=replace(
                base.optimization, layout_feedback_iterations=5
            ),
        ),
        "refinement_1": replace(
            base,
            optimization=replace(
                base.optimization, local_refinement_iterations=1
            ),
        ),
        "refinement_5": replace(
            base,
            optimization=replace(
                base.optimization, local_refinement_iterations=5
            ),
        ),
    }
