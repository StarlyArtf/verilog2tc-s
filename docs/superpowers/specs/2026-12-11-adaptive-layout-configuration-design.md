# Adaptive Layout Configuration Design

## Goal

Replace the legacy `layout`/`routing` configuration model with an explicit
five-domain model while preserving old CLI/JSON behavior. Configuration
describes intent and budgets; physical legality remains authoritative; local
spacing is a runtime plan derived from actual topology and routing demand.

## Architectural Layers

### Config

Immutable, validated user intent. The five public domains are `geometry`,
`placement`, `topology`, `hierarchy`, and `optimization`. Four top-level
intent selectors are also public:

- `objective`: `readable`, `balanced`, or `compact`
- `organization`: `adaptive`, `flat`, or `hierarchical`
- `signal_organization`: `adaptive`, `component_driven`, or
  `backbone_driven`
- `effort`: `fast`, `normal`, or `thorough`

`RoutingOptions` remains an independent internal subobject under
`optimization`; it is not merged into layout scoring.

### PhysicalRules

Fixed TC grid, footprint, pin-access, wire-clearance, collision, and
serialization rules. User values are requests bounded by these rules and can
never disable them. Actual footprint overlap is still rejected by the existing
geometry, DRC, and LVS paths.

### RuntimePlan

Mutable, local decisions produced from the concrete graph and current
placement. `SpacingPlan` belongs here. It starts from local lower bounds,
updates from real pins, nets, skeleton demand, route occupation, congestion,
and available space, and may expand, contract, fill gaps, or relocate a
skeleton. It is not a precomputed global row/column pitch table.

## Public JSON Schema

New documents use:

```json
{
  "schema_version": 2,
  "objective": "balanced",
  "organization": "adaptive",
  "signal_organization": "adaptive",
  "effort": "normal",
  "geometry": {
    "minimum_component_gap": 0,
    "preferred_component_gap": 4,
    "minimum_layer_gap": 1,
    "preferred_layer_gap": 3,
    "minimum_module_gap": 1,
    "preferred_module_gap": 8,
    "pin_clearance": 1,
    "wire_clearance": 1,
    "adaptive_space": true
  },
  "placement": {
    "local_search_radius": 22,
    "candidate_limit": 32,
    "frontier_limit": 3,
    "constructive_beam_width": 4,
    "constructive_candidate_limit": 32,
    "allow_rotations": true,
    "pin_alignment": true,
    "skeleton_attachment": true,
    "gap_search": true
  },
  "topology": {
    "consumer_similarity_threshold": 0.75,
    "skeleton_strategy": "adaptive",
    "skeleton_pitch": 8,
    "skeleton_access_limit": 12,
    "skeleton_candidate_limit": 24,
    "flat_leaf_component_limit": 96
  },
  "hierarchy": {
    "preserve": true,
    "align_repeated_components": true,
    "macro_variant_limit": 4,
    "local_fallback": true
  },
  "optimization": {
    "seed": 20261210,
    "layout_feedback_iterations": 3,
    "local_refinement_iterations": 3,
    "crossing_sweeps": 6,
    "constructive_expansion_budget": 20000,
    "topology_expansion_budget": 12000,
    "routing_search_budget": 24000,
    "routing_ripup_iterations": 4,
    "phase_time_budgets_seconds": {
      "placement": 0.0,
      "routing": 0.0,
      "refinement": 0.0
    },
    "layout_weights": {
      "area": 1,
      "wire_length": 1,
      "bend": 12,
      "crossing": 30,
      "pin_alignment": 3
    },
    "routing": {
      "weights": {
        "length": 1,
        "bend": 12,
        "crossing": 30,
        "congestion": 8,
        "reverse_direction": 10,
        "channel_deviation": 6,
        "low_clearance": 4,
        "zigzag": 15
      }
    }
  }
}
```

`phase_time_budgets_seconds` value `0.0` means no wall-clock limit for that
phase. Positive values are checked at bounded loop boundaries.

The JSON accepts only documented fields. Unknown fields, wrong scalar types,
and values outside the schema ranges are errors. User configuration never
controls TC footprints, legal rotations, collision rules, serialization, DRC,
or LVS.

## Domain Responsibilities

### Geometry

Contains physical preferences only: minimum and preferred component/layer/
module gaps, pin clearance, wire clearance, and whether adaptive local spacing
is enabled. It contains no candidate counts, expansion budgets, or search
radii. Effective channel capacity is measured at runtime; it is not copied
from a desired gap.

### Placement

Contains candidate generation, local range, moves, pin alignment, skeleton
attachment, rotations, and Constructive search width. The local search radius
is independent of every geometry gap.

### Topology

Contains consumer similarity, skeleton strategy, skeleton geometry/candidate
limits, and the local flat-search threshold. Signal classification distinguishes
local branch, region backbone, and global backbone. High fanout, control, or
feedback alone do not automatically create a global skeleton.

### Hierarchy

Contains hierarchy preservation, repeated-structure alignment, physical Macro
strategy and variant limits, recursion depth, and structured local fallback.
The old 220-node whole-design exit is removed; large designs use local
structured placement and only eligible local regions use flat search.

### Optimization

Contains quality selectors, deterministic seed, candidate-competition counts,
local refinement, crossing sweeps, named search budgets, phase time budgets,
layout score weights, and the internal routing subobject. Layout quality
weights and MazeRouter path weights are separate types and cannot be merged.

## ConfigResolver

`ConfigResolver.resolve(layout_mode, json_path, cli_overrides)` is the only
configuration entry point. Precedence is:

```text
schema/mode defaults < effort preset < JSON document < explicit CLI overrides
```

The resolver returns an immutable `ResolvedConfig` plus:

- `sources`: exact source for every effective field
- `migration`: structured legacy-to-new diagnostics
- `usage`: fields read by the selected algorithm
- `unused`: explicit user fields not consumed by that algorithm

Each algorithm records usage through the sidecar tracker; values are immutable.
Debug output writes `effective_config.json` containing the effective config,
sources, migration diagnostics, used fields, and unused fields.

Effort presets scale search only. They never alter physical spacing.

## Legacy Migration

Documents without `schema_version` and containing `layout` and/or `routing`
are legacy documents.

| Legacy field | New field(s) | Rule |
| --- | --- | --- |
| `layout.style=readable` | `objective=readable`, `organization=flat` | Preserves old score and non-hierarchical behavior |
| `layout.style=compact` | `objective=compact`, `organization=flat` | Preserves compact score and non-hierarchical behavior |
| `layout.style=hierarchical` | `objective=readable`, `organization=hierarchical` | Preserves old hierarchy checks |
| `layout.component_spacing` | `geometry.preferred_component_gap` | Physical/floorplan desire |
| `layout.component_spacing` plus `layout.pin_clearance` | `placement.local_search_radius=2*(spacing+clearance+6)` | Preserves old local search reach without future coupling |
| `layout.layer_spacing` | `geometry.minimum_layer_gap`, `geometry.preferred_layer_gap` | Legacy value becomes both bounds |
| `layout.module_spacing` | `geometry.minimum_module_gap`, `geometry.preferred_module_gap` | Legacy value becomes both bounds |
| `layout.pin_clearance` | `geometry.pin_clearance` | Physical pin access preference |
| `layout.preserve_hierarchy` | `hierarchy.preserve` | Same meaning |
| `layout.align_repeated_components` | `hierarchy.align_repeated_components` | Same meaning |
| `layout.crossing_sweeps` | `optimization.crossing_sweeps` | Optimization loop count |
| `layout.placement_iterations` | `optimization.local_refinement_iterations` | Local refinement count |
| `layout.placement_iterations` | `placement.candidate_limit` | Retains old local candidate breadth |
| `layout.layout_feedback_iterations` | `optimization.layout_feedback_iterations` | Same meaning |
| `layout.seed` | `optimization.seed` | Same meaning |
| `routing.wire_spacing` | `geometry.wire_clearance` | Physical legibility lower bound |
| `routing.wire_spacing` | `optimization.routing.wire_spacing` | Internal router compatibility |
| `routing.ripup_iterations` | `optimization.routing_ripup_iterations` | Same meaning |
| `routing.search_budget` | `optimization.routing_search_budget` | Same meaning |
| `routing.weights` | `optimization.routing.weights` | Independent path-search cost |

Legacy CLI `--layout-style readable|compact|hierarchical` receives the same
split. Explicit new CLI selectors override the legacy selector and the source
record shows both. A legacy document migrates deterministically and records
every mapping in `migration`.

## SpacingPlan Runtime Interface

```python
SpacingPlan(geometry: GeometryOptions, rules: PhysicalRules)
plan.seed_floorplan(graph, floorplan, topology)
plan.observe_route(positions, wires, nets, topology)
plan.expand(axis, boundary, amount, reason)
plan.contract(axis, boundary, maximum, reason)
plan.relocate_skeleton(net_id, lane, reason)
plan.gap(axis, boundary) -> int
plan.snapshot() -> tuple[LocalSpacingDecision, ...]
```

`seed_floorplan` creates one decision per adjacent real abstract boundary. It
does not create a global pitch. Initial demand comes from nets crossing that
boundary and their topology groups. Point-to-point demand receives the physical
minimum; parallel/shared demand may receive more. `observe_route` updates only
boundaries intersecting affected nets or congested wire runs.

Expansion is attempted only for a local route failure or measured congestion.
Contraction is attempted only after removing a local demand and must pass a
complete reroute. Skeleton relocation changes only the owning lane/access
geometry and is transactionally validated.

Atomic placement and wire legality remain authoritative. A requested gap of
zero cannot create overlapping footprints or illegal wires.

## Adaptive Topology Placement

Topology floorplan materialization accepts a `SpacingPlan`. Column and row
boundaries use their own gaps. The initial local route may expand failing
boundaries through `expand_for_failed_nets`; successful expansion is retained.
For bounded small regions, extra local gaps are tested for contraction and are
released only when the reroute succeeds and the optimization objective does not
regress.

Only components inside the affected local boundary are moved. The method does
not call a global `component_spacing` adjustment.

## Behavior Tests

The implementation must prove:

1. Reducing preferred component gap does not reduce local search radius.
2. Changing constructive/topology/routing budgets does not change physical
   minimum gaps.
3. A single point-to-point connection uses only the physical local minimum and
   creates no global backbone channel.
4. Local congestion expands only boundaries used by the congested nets.
5. Two regions can have different actual gaps in one layout.
6. A skeleton gap responds to measured functional footprint width and access
   demand.
7. Removing a shared-net demand allows its boundary to contract.
8. Changing the consumer-similarity threshold changes topology skeleton
   grouping/behavior.
9. Changing `skeleton_strategy` changes candidate order or retained skeleton
   geometry.
10. Unrelated topology options do not change semantic candidate output.
11. All four entry paths use `ConfigResolver`: normal compile, pipeline,
    compact-topology, and local geometry.
12. Debug output records effective values, sources, used fields, and unused
    explicit fields.

## Sensitivity Experiment

Add `tools/benchmark_layout_config_sensitivity.py`. It fixes seed, graph, search
budgets, and all unrelated settings, then performs single-variable comparisons
for preferred component gap, local search radius, skeleton strategy, placement
feedback, and refinement counts. It records:

- actual area
- total wire length
- bend count
- crossing count
- direct-pin connection ratio
- local unused space
- skeleton retention
- runtime
- search failure/fallback
- DRC, LVS, v16 read-back, and equivalence

The experiment runs representative point-to-point, branch, wide ALU, and
sequential circuits. Results are reported without selecting only favorable
configurations. If a parameter has no effect on a circuit class, that is an
explicit result and must be explained.

## Error Handling and Fallback

- Unknown or mistyped fields fail before layout.
- Legacy migration ambiguity fails rather than silently choosing a field.
- Invalid intent combinations fail before layout.
- Exceeded phase budgets produce a trace event and use the selected fallback.
- Semantic fallback receives the resolver-produced config and records its own
  source/usage set.
- DRC/LVS/read-back failures reject the candidate; they never fall back to an
  illegal geometry.

## Compatibility

Existing Python callers that use `LayoutConfig().layout` and `override(style=,
seed=)` continue to work through a deprecated compatibility view. Existing
semantic layout, pipeline, and CLI shortcuts remain accepted. Existing
configuration files continue to load through migration. New algorithms read
only explicit domain fields and no longer derive search radius from geometry.
