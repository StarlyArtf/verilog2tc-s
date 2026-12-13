# Adaptive Layout Configuration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use
> superpowers:executing-plans to implement this plan task-by-task. Steps use
> checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the coupled legacy layout configuration with a validated
five-domain configuration model, mode-specific resolved settings, physical-rule
guards, and a dynamic local `SpacingPlan`, while preserving legacy JSON/CLI
behavior and semantic fallback.

**Architecture:** Add immutable config domains and an internal routing
subobject, then route every entry point through `ConfigResolver`. Add
`PhysicalRules` as a non-configurable legality layer and `SpacingPlan` as a
mutable runtime layer. Feed nonuniform local gaps into topology materialization
and expand/contract them transactionally from real route demand.

**Tech Stack:** Python 3.14, dataclasses, unittest, existing Yosys/TC-IR/
constructive/topology/MazeRouter/DRC/LVS/Icarus stack.

**Spec:** `docs/superpowers/specs/2026-12-11-adaptive-layout-configuration-design.md`

## Global Constraints

- No user configuration can weaken TC footprint, pin, collision, wire, DRC,
  LVS, or serialization rules.
- Config values are immutable after resolution.
- `SpacingPlan` updates are local and may be revised after route observations.
- Preferred geometry never controls candidate count, search radius, or budget.
- Every layout/routing budget is independent of physical gaps.
- Legacy `layout/routing` JSON and `--layout-style` remain accepted.
- Semantic fallback uses an explicitly resolved, traceable configuration.
- Every production change begins with a failing test.
- The old whole-design 220-node topology exit is removed; large designs use
  local structured placement and bounded local searches.
- All success claims require a full `python -m unittest discover` run.

## Review Focus

- A zero or tiny preferred gap must never allow footprint/pin collisions.
- A topology setting must not affect semantic candidate selection or output.
- Unknown, mistyped, and ambiguous legacy fields must fail before layout.
- Adaptive expansion must not move unrelated regions.
- A successful route followed by demand removal must be able to contract the
  relevant local gap without increasing crossings or breaking logical buses.

---

### Task 1: Five-Domain Config Model and Resolver

**Files:**

- Modify: `verilog2tc/tc_layout_config.py`
- Create: `verilog2tc/tc_config_resolver.py`
- Test: `tests/test_config_resolver.py`

**Interfaces:**

- Produces: `GeometryOptions`, `PlacementOptions`, `TopologyOptions`,
  `HierarchyOptions`, `LayoutWeights`, `OptimizationOptions`,
  `ResolvedConfig`, `ConfigUsage`, `ConfigResolver.resolve(...)`.
- Preserves: `LayoutOptions`, `RoutingOptions`, `RoutingWeights`,
  `LayoutConfig().layout`, `LayoutConfig().override(style=..., seed=...)`.
- `ConfigResolver.resolve(*, mode: str, json_path: str | Path | None = None,
  cli_overrides: Mapping[str, object] | None = None) -> ResolvedConfig`.
- `ResolvedConfig.config: LayoutConfig`, `.sources: dict[str, str]`,
  `.migration: tuple[dict, ...]`, `.usage: ConfigUsage`.

- [ ] **Step 1: Write failing tests for v2 parsing, source precedence, and migration**

Tests create a legacy JSON with `component_spacing=7`, `pin_clearance=2`,
`placement_iterations=5`, and routing values, and assert:

```python
resolved = ConfigResolver.resolve(mode="topology", json_path=path)
self.assertEqual(resolved.config.geometry.preferred_component_gap, 7)
self.assertEqual(resolved.config.placement.local_search_radius, 30)
self.assertEqual(resolved.config.optimization.local_refinement_iterations, 5)
self.assertEqual(resolved.config.routing.search_budget, 24000)
self.assertEqual(resolved.sources["geometry.preferred_component_gap"], "json:legacy.layout.component_spacing")
self.assertTrue(any(entry["legacy"] == "layout.component_spacing" for entry in resolved.migration))
```

Additional tests assert effort presets are applied before JSON, explicit CLI
values win, unknown new fields fail, and legacy/new schemas cannot be mixed.

- [ ] **Step 2: Run RED**

Run: `py -3.14 -m unittest tests.test_config_resolver -v`

Expected: import failure for `tc_config_resolver`.

- [ ] **Step 3: Implement immutable domains, validation, effort presets, and legacy migration**

Use integer ranges from the spec. Keep `routing` as a separate internal
`RoutingOptions` field on `LayoutConfig`; new JSON places routing under
`optimization.routing`. Record every legacy mapping in `migration`.

- [ ] **Step 4: Implement source tracking and usage sidecar**

`ConfigUsage.mark(*paths)` records consumed fields. `ResolvedConfig.debug_dict()`
returns effective values, source per leaf field, migration entries, used fields,
and explicit fields not marked used.

- [ ] **Step 5: Run GREEN and compatibility tests**

Run:

```powershell
py -3.14 -m unittest tests.test_config_resolver tests.test_layout -v
```

Expected: all pass, including old `override(style=...)` behavior.

### Task 2: Unified Entry-Point Resolution and Debug Config

**Files:**

- Modify: `verilog2tc/cli.py`
- Modify: `verilog2tc/tc_route.py`
- Modify: `verilog2tc/tc_topology_compaction.py`
- Modify: `verilog2tc/tc_layout_debug.py`
- Modify: `tests/test_cli_shortcuts.py`
- Modify: `tests/test_pipeline_command.py`
- Create: `tests/test_config_entrypoints.py`

**Interfaces:**

- Consumes: `ConfigResolver.resolve`, `ResolvedConfig`.
- Produces: CLI flags `--objective`, `--organization`,
  `--signal-organization`, `--effort`.
- `compile_verilog_to_tc(..., config_metadata: ResolvedConfig | None = None)`.
- `route_and_emit(..., config_metadata: ResolvedConfig | None = None)`.
- Debug file `layout_debug/effective_config.json`.

- [ ] **Step 1: Write failing entry-point tests**

Assert normal compile, pipeline, `compact-topology`, and local geometry receive
the same domain values from one JSON. Assert `--layout-style compact` and
`--effort thorough` resolve with source strings, and conflicting new CLI intent
is deterministic. Assert debug contains `effective_config.json`.

- [ ] **Step 2: Run RED**

Run:

```powershell
py -3.14 -m unittest tests.test_config_entrypoints tests.test_cli_shortcuts tests.test_pipeline_command -v
```

Expected: missing flags, missing resolver calls, or missing debug file.

- [ ] **Step 3: Integrate resolver into every entry point**

Normal compile and pipeline resolve their actual layout mode. `compact-topology`
adds `-c/--layout-config`, intent flags, seed, and effort, then passes the
resolved config into `compact_topology`, residual refinement, and local
geometry. Do not instantiate a fresh default for any specialized stage.

- [ ] **Step 4: Write debug metadata**

`effective_config.json` records mode, full effective config, sources, migration,
used fields, and unused explicit fields. Mark the exact mode-consumed fields.

- [ ] **Step 5: Run GREEN**

Run:

```powershell
py -3.14 -m unittest tests.test_config_entrypoints tests.test_cli_shortcuts tests.test_pipeline_command -v
```

Expected: all pass.

### Task 3: PhysicalRules and Dynamic Local SpacingPlan

**Files:**

- Create: `verilog2tc/tc_physical_rules.py`
- Create: `verilog2tc/tc_spacing.py`
- Create: `tests/test_adaptive_spacing.py`

**Interfaces:**

- Produces: `PhysicalRules.minimum_component_gap(requested) -> int`,
  `minimum_wire_clearance(requested) -> int`.
- Produces: `LocalSpacingDecision`, `SpacingPlan`.
- `SpacingPlan.seed_floorplan(graph, floorplan, topology) -> None`.
- `SpacingPlan.gap(axis: int, boundary: int) -> int`.
- `SpacingPlan.expand(axis, boundary, amount, reason) -> None`.
- `SpacingPlan.contract(axis, boundary, maximum, reason) -> bool`.
- `SpacingPlan.observe_route(positions, wires, nets, topology) -> None`.
- `SpacingPlan.expand_for_failed_nets(failed, floorplan, graph) -> tuple[...]`.
- `SpacingPlan.snapshot() -> tuple[LocalSpacingDecision, ...]`.

- [ ] **Step 1: Write failing physical and spacing tests**

Assert a zero requested component gap still rejects overlapping footprints.
Assert a point-to-point boundary uses the physical minimum, parallel shared
nets obtain a larger local gap, two boundaries can differ, and clearing a
demand permits contraction. Assert changing `placement.local_search_radius` or
search budgets does not change `gap`.

- [ ] **Step 2: Run RED**

Run: `py -3.14 -m unittest tests.test_adaptive_spacing -v`

Expected: missing modules/classes.

- [ ] **Step 3: Implement PhysicalRules**

Use `tc_geometry.MIN_COORD/MAX_COORD`, actual footprints, and existing collision
validators as authorities. Configuration only supplies a lower-bound request.

- [ ] **Step 4: Implement SpacingPlan**

Create one decision per actual adjacent floorplan boundary. Derive demand from
nets crossing the boundary and topology groups. Keep per-boundary mutable
actual gaps and reasons. Route observation updates only intersecting boundaries.

- [ ] **Step 5: Run GREEN**

Run: `py -3.14 -m unittest tests.test_adaptive_spacing -v`

Expected: all pass.

### Task 4: Adaptive Topology Materialization and Transactional Resizing

**Files:**

- Modify: `verilog2tc/tc_topology_layout.py`
- Modify: `verilog2tc/tc_topology_compaction.py`
- Modify: `tests/test_topology_layout.py`
- Modify: `tests/test_topology_compaction.py`
- Modify: `tests/test_adaptive_spacing.py`

**Interfaces:**

- `materialize_floorplan(..., spacing: SpacingPlan | None = None)`.
- Topology traces include `spacing` snapshots and expansion/contraction events.
- `_route_positions` raises a route failure carrying `failed_nets`.

- [ ] **Step 1: Write failing behavior tests**

Assert a simple point-to-point topology layout has no global backbone and uses
only minimum local boundary demand. Inject a branch into one region and assert
only that region expands. Remove the branch and assert the affected gap
contracts after a successful reroute. Assert nonuniform gaps exist before
routing.

- [ ] **Step 2: Run RED**

Run:

```powershell
py -3.14 -m unittest tests.test_adaptive_spacing tests.test_topology_layout -v
```

Expected: topology still uses uniform `min_gap=1` or layout still exits at 220
nodes.

- [ ] **Step 3: Materialize with nonuniform local gaps**

Use `spacing.gap(0, index)` and `spacing.gap(1, index)` while materializing
columns and rows. Do not derive gaps from search budgets or placement radius.

- [ ] **Step 4: Add bounded transaction feedback**

On route failure, expand boundaries crossed by failed nets and reroute within
the refinement budget. On success, try contracting only boundaries whose added
demand disappeared; accept only a legal reroute satisfying the existing
objective and logical-bus retention constraints.

- [ ] **Step 5: Run GREEN**

Run:

```powershell
py -3.14 -m unittest tests.test_adaptive_spacing tests.test_topology_layout tests.test_topology_compaction -v
```

Expected: all pass, including point-to-point, branch, ALU, and compaction tests.

### Task 5: Topology Strategy, Hierarchy, and Search Budgets

**Files:**

- Modify: `verilog2tc/tc_network_topology.py`
- Modify: `verilog2tc/tc_topology_layout.py`
- Modify: `verilog2tc/tc_constructive.py`
- Modify: `verilog2tc/tc_local_geometry.py`
- Modify: `verilog2tc/tc_route.py`
- Modify: `tests/test_network_topology.py`
- Modify: `tests/test_constructive_layout.py`
- Modify: `tests/test_topology_compaction.py`

**Interfaces:**

- `analyze_network_topology(..., options: TopologyOptions | None = None)`.
- `layout_topology(..., max_expansions: int | None = None,
  skeleton_pitch: int | None = None)`.
- `construct_layout(..., beam_width=None, max_frontier_choices=None,
  max_candidates=None, max_expansions=None)`.
- Local geometry reads `placement.local_search_radius` and
  `placement.candidate_limit`.

- [ ] **Step 1: Write failing sensitivity tests**

Assert lowering the consumer-similarity threshold creates a shared group that
does not exist at a higher threshold. Assert `component_driven` removes global
skeletons, `backbone_driven` retains only cross-region/shared backbones, and
semantic output is unchanged when topology-only fields change. Assert local
radius stays fixed when preferred gap changes.

- [ ] **Step 2: Run RED**

Run:

```powershell
py -3.14 -m unittest tests.test_network_topology tests.test_constructive_layout tests.test_topology_compaction -v
```

Expected: hardcoded `0.75`, 32/220/12000 values, or ignored strategy fields.

- [ ] **Step 3: Wire algorithm controls to explicit fields**

Replace hardcoded topology threshold, skeleton strategy, pitch, candidate
limits, flat leaf limit, Constructive beam/frontier/candidate limits, local
geometry radius/candidate limit, and named budgets. Add phase-budget deadline
checks at loop boundaries.

- [ ] **Step 4: Convert the 220-node guard to local fallback**

Large designs must continue through structured floorplanning. Only regions over
`flat_leaf_component_limit` skip flat search and use reserved/structured local
fallback.

- [ ] **Step 5: Run GREEN**

Run:

```powershell
py -3.14 -m unittest tests.test_network_topology tests.test_constructive_layout tests.test_topology_compaction tests.test_topology_layout -v
```

Expected: all pass and strategy changes produce different traces.

### Task 6: Separate Layout Objectives from Route Search Costs

**Files:**

- Modify: `verilog2tc/tc_layout_metrics.py`
- Modify: `verilog2tc/tc_route.py`
- Modify: `verilog2tc/tc_topology_layout.py`
- Create: `tests/test_config_behavior.py`

- [ ] **Step 1: Write failing objective tests**

Assert layout `objective=compact` changes candidate ranking without changing
router weights. Assert editing `optimization.routing.weights` changes path
search but not layout objective weights. Assert effort changes budgets and
crossing sweeps but never geometry gaps.

- [ ] **Step 2: Run RED**

Run: `py -3.14 -m unittest tests.test_config_behavior -v`

Expected: missing objective-aware cost or shared weight alias.

- [ ] **Step 3: Implement separate scoring APIs**

Pass `objective` and `LayoutWeights` to `placement_cost`; keep
`RoutingWeights` only in `MazeRouter`. Define readable/balanced/compact
weight profiles while preserving exact legacy readable behavior.

- [ ] **Step 4: Run GREEN**

Run:

```powershell
py -3.14 -m unittest tests.test_config_behavior tests.test_layout -v
```

Expected: all pass.

### Task 7: Sensitivity Benchmark, Documentation, and Full Validation

**Files:**

- Create: `tools/benchmark_layout_config_sensitivity.py`
- Create: `docs/adaptive-layout-configuration.md`
- Modify: `README.md`
- Generate: `out/config-sensitivity/`

- [ ] **Step 1: Add a deterministic single-variable benchmark runner**

Use fixed graph and seed. Vary one of preferred component gap, local search
radius, skeleton strategy, layout feedback iterations, and refinement count at
a time. Record all spec metrics plus DRC/LVS/equivalence and fallback status.

- [ ] **Step 2: Run representative circuits**

Run point-to-point, branch, ALU, wide ALU, and counter/FSM cases with old and
new configs. Include neutral and negative results.

- [ ] **Step 3: Document schema, advanced fields, migration, and public guidance**

Document user intent fields first, advanced geometry/strategy second, and
research budgets last. State which fields are mode-specific and that no manual
spacing tuning is required for normal use.

- [ ] **Step 4: Run full regression**

Run:

```powershell
py -3.14 -m unittest discover -s tests -p 'test_*.py' -v
```

Expected: zero failures.

- [ ] **Step 5: Re-run the 512-bit ALU validation**

Use the same physical netlist and search budget for baseline and adaptive
configuration. Export SVGs and `circuit.data`, then verify DRC, v16 read-back
LVS, logical-bus retention, and 200-cycle Icarus equivalence.
