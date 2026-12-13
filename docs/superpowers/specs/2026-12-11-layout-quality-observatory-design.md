# Layout Quality Observatory Design

## Scope

This is stage 1 of the approved three-stage program. It changes diagnostics,
measurement, and visualization only. It must not change placement strategy,
scoring weights, SpacingPlan policy, routing policy, or recursive Macro
architecture.

The observatory must make layout defects reproducible and explainable. It must
not claim that one layout strategy is inherently better.

## Source of Truth

Final physical metrics come from serializing, parsing, validating, and reading
back each final board. Planning coordinates and planned skeletons may be kept as
separate diagnostic data, but they never substitute for final physical values.

Missing values are `null` with an explicit unavailable reason. Zero is reserved
for a measured zero.

## Layout Variants

Every case produces four variants:

1. `semantic`
2. `topology`
3. `topology_local`
4. `topology_2d`

`topology_local` and `topology_2d` must start from exactly the same serialized
topology board. `topology_local` represents the post-processing state before
the two-dimensional operator; `topology_2d` is the next state.

If topology has a whole-circuit fallback, independent post-processing results
are marked unavailable. A separately labelled fallback-postprocessing run may
be recorded, but it cannot be merged into independent topology results.

## Multidimensional Status

Each variant records:

- `requested_layout`
- `actual_placement_strategy`
- `actual_routing_strategy`
- `topology_completion`
- `local_fallbacks`
- `whole_circuit_fallback`
- `skeleton_status`
- `postprocessing_history`
- `validation_status`
- stage and cumulative runtime

`topology_completion` is one of:

- `independent`
- `independent_local_structure`
- `local_routing_fallback`
- `whole_circuit_fallback`
- `not_applicable`
- `unavailable`

Placement fallback, routing fallback, skeleton discard, and post-processing
failure are independent fields.

## Process Isolation and Recovery

Semantic and topology initial-layout requests execute in independent child
processes. Observer timeouts do not modify production search budgets.

Budgets:

- per initial-layout task
- per circuit
- whole benchmark

The worker writes progress after frontend, mapping, layout, and post-processing
stages. Results and circuit files are atomically persisted. A rerun with the
same output directory reuses completed tasks; `--force` permits an explicit
restart.

On timeout, the child is terminated and the case records `timeout`, the last
completed stage, elapsed budget, and any partial success. The remaining task
continues if budgets allow. Failure stages distinguish frontend, mapping,
placement, routing, validation, fallback, post-processing, timeout, and
dependency-unavailable errors. Semantic failure never implies topology failure.

## Unified Physical Metrics

All metrics are computed from a read-back board and graph.

Definitions:

- `component_bbox_area`: bounding box of verified component body and pin
  geometry, ports included.
- `core_component_bbox_area`: same, ports excluded.
- `full_circuit_bbox_area`: bounding box of all verified component geometry and
  actual wire geometry.
- `component_body_occupied_area`: unique cells in component bodies.
- `pin_occupied_area`: unique pin cells.
- `physical_wire_occupied_area`: unique cells occupied by wires.
- `total_occupied_area`: union of component bodies, pins, and wire cells.
- `physical_wire_length`: unit edges counted once per physical net.
- `logical_bit_wire_length`: physical unit edges multiplied by net width, then
  summed.

Port inclusion is explicit in a `definitions` object. The system never reports
an ambiguous bare `area`.

The metric result also records:

- turns
- same-net connection junctions
- non-connected crossings
- wire records
- physical nets
- branch count
- component count with and without ports

The simple-chain semantic area defect is fixed by using the verified read-back
bounding box instead of multiplying raw anchor bounds.

## Human-Layout Diagnostics

### Local Direct Connection

- two-terminal actual pin distances
- no-turn direct ratio for two-terminal nets
- direct-adjacent functional component ratio
- two-terminal detour ratio distribution
- auxiliary-to-service actual pin distance
- local net length median, P90, and maximum

Multi-terminal nets are excluded from two-terminal direct-connection
denominators.

### Shared-Line Organization

- shared physical-trunk length
- branch total and average access length
- trunk-to-branch ratio
- trunk orientation consistency
- parallel-group regularity
- consumer spacing regularity along trunk
- shared-line crossing density
- unused or consumerless trunk length

No single preferred direction is imposed: long trunks are not automatically
good or bad.

### Functional Locality

- intra-region net length
- inter-region net length
- strongly related component actual pin distance
- intra-region empty space
- unrelated wire intrusion
- repeated-structure shape consistency and required variation

These diagnostics remain separate. The observatory does not create a single
unvalidated naturalness score.

## Skeleton Retention

Planned and final skeleton data are compared per net and per trunk.

Statuses:

- `direct_retained`
- `repaired_retained`
- `relocated_retained`
- `discarded`
- `unavailable`

For each net retain:

- planned trunk length
- final trunk length
- geometry coverage ratio
- consumer-access retention ratio
- covered consumer IDs
- branch access distances
- unused trunk length
- matching translation, when applicable

Geometry comparison uses same-net unit segments in a shared coordinate system.
Translation, compaction, and relocation use recorded moves or locally tested
translations. Similar geometry produced by an unseeded route is not counted as
retention without trunk coverage and consumer-access evidence.

## SpacingPlan Observation

The board bounds are classified into:

- `occupied`: real component bodies, pins, and final wires
- `required_clearance`: physically necessary pin/component/wire clearance
- `routing_demand`: actual useful route cells and direct local access corridors
- `temporary_reserved`: planned gap that is not yet occupied
- `unknown`: space with insufficient evidence to classify
- `invalid_empty`: large empty area with no clearance, routing, structural, or
  functional-region purpose

The classification is ordered and non-overlapping for visualization. Each
SpacingPlan decision records axis, boundary, minimum, preferred, actual,
related nets, reasons, expansion count, and contraction count.

Decisions may reference a shared geometry variable. JSON and SVG diagnostics
show its scope and structural members so intentional structure-aware spacing is
distinguishable from a broken rigid group.

Adaptive spacing is compared with fixed minimum, medium, and preferred spacing.
The comparison reports which boundaries differ and whether the difference is
explained by route or access demand.

## SVG Outputs

For each case:

- `comparison.svg`: four variants with a common grid scale and shared color
  semantics
- `overview.svg`: complete fit-to-view sheet
- `<variant>/preview.svg`: complete individual preview
- `<variant>/role_colored.svg`: network-role visualization
- `<variant>/game_style.svg`: close-to-TC visual style
- `<variant>/spacing_map.svg`: ordered SpacingPlan space classes
- `issues/<issue>.svg`: local zoom and highlight for each issue

All SVGs use vector primitives and preserve component IDs, net IDs, regions, and
diagnostic metadata in `<title>` or `data-*` attributes.

## Issue Report

Automatically rank and record:

- longest two-terminal connection
- highest detour network
- densest crossing hotspot
- largest potential invalid empty area
- auxiliary farthest from its service target
- shared skeleton with longest branch access
- region with worst repeated-structure irregularity

Each issue contains metrics, diagnosis, component IDs, net IDs, bounds, and an
optional zoom SVG.

## Validation

Each variant records:

- DRC
- v16 read-back
- LVS
- limited-cycle Icarus result and cycle count, when applicable

The report wording is `finite_cycle_simulation`, never formal equivalence.

## Public API Contract

`LayoutConfig()` remains the legacy-compatible direct constructor and keeps
fixed spacing. `ConfigResolver.resolve(mode="topology").config` enables
adaptive topology spacing. A public contract test must pin both behaviors so a
caller does not accidentally bypass resolver defaults.

## Test Strategy

Independent unit fixtures verify:

- known component and complete-circuit areas
- straight and multi-turn wires
- same-net shared edges counted once
- connection junctions versus non-connected crossings
- a three-terminal branch
- skeleton direct, translated, partially repaired, and discarded cases
- required clearance, temporary reservation, unknown space, and invalid empty
  space
- missing values represented as unavailable/null
- independent topology, local routing fallback, and whole-circuit fallback
- deterministic output for fixed graph/config/seed

Existing 168 tests remain green. Representative real circuits are then run
through the full export/read-back/DRC/LVS path.

## Deliverable

A single `out/layout-quality/<run>/index.html` and `report.json` expose:

- four-stage comparisons
- full and local images
- physical metrics
- SpacingPlan allocation
- skeleton retention
- fallback and validation status
- ranked layout issues
- effective config

Full ALU and RV32I may remain unavailable as independent topology results; the
report must show and explain that state rather than hide it.
