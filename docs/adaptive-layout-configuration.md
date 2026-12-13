# Adaptive Layout Configuration

The compiler now separates user intent, physical rules, and runtime geometry
decisions.

- **Config** is immutable and describes quality preference, strategy, and
  budgets.
- **PhysicalRules** contains non-overridable TC grid, footprint, pin, wire,
  DRC, LVS, and serialization constraints.
- **RuntimePlan** contains decisions derived from the concrete graph, such as
  `SpacingPlan` local boundary gaps.

Configuration never makes an illegal footprint or wire legal.

## New Schema

New files use `schema_version: 2` and five nested domains:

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

A zero value for a phase in `phase_time_budgets_seconds` disables its limit.
One search shares placement, routing and refinement budgets across backend
attempts. Routing pauses placement accounting. Trial routes within refinement
count toward refinement only. The checks are cooperative, so elapsed time can
exceed the limit until the next checkpoint. Completed candidates remain eligible
for strict readback. Exhaustion without a legal solution stops export.
See `layout_search.json` under `budget` for elapsed times and exhausted phases.

In adaptive spacing, `minimum_layer_gap` applies between columns and
`minimum_module_gap` applies across adjacent rows or columns with disjoint
top-level instance groups. Contraction preserves these minima. Channel pitch
uses the larger of `wire_clearance` and `routing.wire_spacing`. These are
planning controls, separate from electrical validation.

## Precedence

Every entry point uses the same resolver:

```text
mode defaults < effort preset < JSON < explicit CLI
```

Supported intent flags:

```powershell
--objective readable|balanced|compact
--organization adaptive|flat|hierarchical
--signal-organization adaptive|component_driven|backbone_driven
--effort fast|normal|thorough
```

These flags work in normal compilation, `pipeline`, and
`compact-topology`. `--layout-style` and `--layout-seed` remain supported.

`--layout-debug` writes `layout_debug/effective_config.json`; standalone
`compact-topology` writes `effective_config.json` at its output root. The file
records the effective values, every field source, migration diagnostics,
fields used by the selected mode, and explicit fields unused by that mode.

## Legacy Migration

Legacy `layout`/`routing` files are detected automatically. Important split
rules:

- `layout.style` becomes `objective` plus `organization`.
- `layout.component_spacing` becomes the preferred component gap and preserves
  its old local-search radius through
  `2 * (component_spacing + pin_clearance + 6)`.
- `layout.placement_iterations` maps to local refinement and local candidate
  breadth.
- `routing.wire_spacing` maps to physical wire clearance and the internal
  router wire spacing.
- Router weights remain separate from layout objective weights.

Every conversion is recorded in `migration`. Unknown, mistyped, or mixed
legacy/new fields fail before layout.

## Adaptive Topology Spacing

Topology mode starts from local physical minimums. `SpacingPlan` creates one
decision per real adjacent floorplan boundary. A point-to-point connection
uses the minimum; shared/parallel nets may expand only the boundaries they
cross. Route failures can expand the affected boundary and retry. Runtime
observations can release local demand without changing unrelated regions.

The old 220-component whole-design topology exit is gone. Designs above
`topology.flat_leaf_component_limit` continue through structured local
placement instead of abandoning topology as a whole.

Normal users should choose `objective`, `organization`,
`signal_organization`, and `effort`. Geometry and research budgets are
advanced controls; manual per-region spacing is not required.

## Sensitivity Experiment

Run:

```powershell
py -3.14 tools/benchmark_layout_config_sensitivity.py --case point --case branch
py -3.14 tools/benchmark_layout_config_sensitivity.py --case alu --case counter
py -3.14 tools/benchmark_layout_config_sensitivity.py --case counter --verify -n 200
```

Results are written under `out/config-sensitivity/`. Each variant changes one
semantic control while fixing seed, topology, and unrelated budgets.
