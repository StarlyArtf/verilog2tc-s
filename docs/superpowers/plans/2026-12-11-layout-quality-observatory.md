# Layout Quality Observatory Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use
> superpowers:executing-plans to implement this plan task-by-task. Steps use
> checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a read-back, same-scale, multidimensional acceptance system for
semantic, topology, topology-local, and topology-2D layouts without changing
layout algorithms.

**Architecture:** Add observation-only modules for physical metrics, skeleton
retention, spacing classification, SVG rendering, four-variant orchestration,
and issue ranking. All evidence starts from validated `circuit.data` read-back;
planned data is attributed separately.

**Tech Stack:** Python 3.14, existing TC-IR/Yosys/MazeRouter/SpacingPlan/
Skeleton/DRC/LVS/Icarus stack, unittest, standalone SVG/HTML.

**Spec:** `docs/superpowers/specs/2026-12-11-layout-quality-observatory-design.md`

## Global Constraints

- Freeze layout strategy, scoring weights, geometry operators, and recursive
  Macro architecture.
- All final geometry metrics come from serialized, parsed, read-back boards.
- Missing values are `null` with an unavailable reason; numeric zero means a
  measured zero.
- Multi-terminal nets are excluded from two-terminal directness denominators.
- Four variants use common grid scale and color semantics.
- Topology whole-circuit fallback is never reported as independent topology.
- 200 cycles is labelled `finite_cycle_simulation`.
- Existing 168 tests remain green.
- Do not add configuration fields for the observatory.

## Review Focus

- A cell shared by two wire records of one net must count once physically.
- A crossing point must not be confused with a same-net connection junction.
- A translated skeleton with preserved consumers must not be called discarded.
- An unseeded route with similar shape but no access evidence must not count as
  retained.
- Empty cells adjacent to legal pin access must not be labelled invalid.

---

### Task 1: Unified Physical Metrics

**Files:**
- Create: `verilog2tc/tc_layout_quality.py`
- Create: `tests/test_layout_quality_metrics.py`

**Interfaces:**
- Produces: `measure_physical_layout(graph, board) -> dict`
- Produces: `measure_local_directness(graph, board) -> dict`
- Produces: `measure_shared_organization(graph, board) -> dict`
- Produces: `measure_functional_locality(graph, recognition, board) -> dict`

- [ ] **Step 1: Write failing known-geometry tests**

Fixtures assert a two-component straight-wire board has hand-derived component,
full-circuit, body, pin, and wire areas; a duplicate physical edge of one net
counts once while logical-bit length uses width; a same-net tee is one
connection junction; two distinct collinear/crossing nets are a non-connected
crossing.

- [ ] **Step 2: Run RED**

Run: `py -3.14 -m unittest tests.test_layout_quality_metrics -v`

Expected: missing module/function.

- [ ] **Step 3: Implement read-back measurement**

Use verified footprints, unique per-net unit edges, unique occupied cells, and
`(max-min+1)` extents. Include explicit port inclusion and unavailable reasons.

- [ ] **Step 4: Implement human-layout diagnostics**

Compute two-terminal distance/directness/detour, auxiliary service distance,
length distributions, shared trunk/branch proxies, orientation, crossing
density, region locality, and repeated-shape variance.

- [ ] **Step 5: Run GREEN**

Run: `py -3.14 -m unittest tests.test_layout_quality_metrics -v`

Expected: all pass.

### Task 2: Skeleton Retention Comparison

**Files:**
- Create: `verilog2tc/tc_skeleton_retention.py`
- Create: `tests/test_skeleton_retention.py`

**Interfaces:**
- Produces: `compare_skeleton_retention(planned, final, graph, board) -> dict`

- [ ] **Step 1: Write failing classification tests**

Fixtures cover exact retention, translation by a known vector, partial repair,
complete discard, missing planned data, and an unseeded similar shape without
consumer evidence.

- [ ] **Step 2: Run RED**

Run: `py -3.14 -m unittest tests.test_skeleton_retention -v`

Expected: missing module.

- [ ] **Step 3: Implement segment-coverage matching**

Compare same-net unit segments after exact, recorded, and candidate translation
matching. Require trunk coverage and consumer-access evidence before classifying
retention.

- [ ] **Step 4: Run GREEN**

Run: `py -3.14 -m unittest tests.test_skeleton_retention -v`

Expected: all pass.

### Task 3: SpacingPlan Space Classification and Map

**Files:**
- Create: `verilog2tc/tc_spacing_observation.py`
- Create: `tests/test_spacing_observation.py`

**Interfaces:**
- Produces: `classify_layout_space(graph, board, spacing, recognition) -> dict`
- Produces: `render_spacing_map(observation, bounds) -> str`

- [ ] **Step 1: Write failing space-class tests**

Fixtures assert overlap priority, necessary pin clearance, temporary reserved
gap, unknown cells near functional regions, and a large unrelated empty area
classified as potential invalid.

- [ ] **Step 2: Run RED**

Run: `py -3.14 -m unittest tests.test_spacing_observation -v`

Expected: missing module.

- [ ] **Step 3: Implement ordered space classification**

Use final bodies/pins/wires, physical clearance, direct access corridors,
SpacingPlan decisions, functional regions, and insufficient-evidence fallback.

- [ ] **Step 4: Implement vector spacing SVG**

Render non-overlapping classes and decision metadata.

- [ ] **Step 5: Run GREEN**

Run: `py -3.14 -m unittest tests.test_spacing_observation -v`

Expected: all pass.

### Task 4: Common-Scale SVG and Preview Renderer

**Files:**
- Create: `verilog2tc/tc_quality_preview.py`
- Create: `tests/test_quality_preview.py`

- [ ] **Step 1: Write failing SVG tests**

Assert common bounds produce the same grid unit scale in every panel, role
colors differ by role, IDs appear in accessible metadata, and fit-to-view uses a
scalable `viewBox`.

- [ ] **Step 2: Run RED**

Run: `py -3.14 -m unittest tests.test_quality_preview -v`

Expected: missing renderer.

- [ ] **Step 3: Implement preview and contact sheet**

Provide `render_preview`, `render_role_map`, `render_game_style`, and
`render_contact_sheet`.

- [ ] **Step 4: Run GREEN**

Run: `py -3.14 -m unittest tests.test_quality_preview -v`

Expected: all pass.

### Task 5: Four-Variant Orchestration and Multidimensional Status

**Files:**
- Create: `verilog2tc/tc_layout_observatory.py`
- Create: `tests/test_layout_observatory.py`
- Modify: `verilog2tc/tc_topology_benchmark.py`

**Interfaces:**
- Produces: `observe_layouts(graph, config, *, recognition=None,
  observer=None) -> dict`
- Produces: `write_quality_report(directory, report, graph, artifacts) -> None`

- [ ] **Step 1: Write failing orchestration tests**

Use small graphs and observer fakes only at the expensive export boundary.
Assert topology-local and topology-2D start from one binary topology board,
runtime accumulation, status classification, and no independent post-processing
after whole-circuit fallback.

- [ ] **Step 2: Run RED**

Run: `py -3.14 -m unittest tests.test_layout_observatory -v`

Expected: missing orchestrator.

- [ ] **Step 3: Implement four variants**

Compile semantic and topology with `route_and_emit`; create one validated Stage
from the topology board; call local geometry observation-only; take pre-2D and
2D stages from the same run.

- [ ] **Step 4: Implement status and report data**

Record independent/local/whole status, placement and routing strategies,
fallbacks, post-processing history, validation, effective config, and finite
cycle simulation labels.

- [ ] **Step 5: Run GREEN**

Run: `py -3.14 -m unittest tests.test_layout_observatory -v`

Expected: all pass.

### Task 6: Issue Ranking, CLI, and HTML Entry Point

**Files:**
- Create: `tools/layout_quality_observatory.py`
- Modify: `verilog2tc/tc_layout_observatory.py`
- Create: `tests/test_layout_quality_report.py`
- Create: `docs/layout-quality-observatory.md`
- Modify: `README.md`

- [ ] **Step 1: Write failing issue/report tests**

Assert ranked longest point-to-point, highest detour, crossing hotspot, invalid
empty, farthest auxiliary, longest skeleton access, and zoom artifact naming.

- [ ] **Step 2: Run RED**

Run: `py -3.14 -m unittest tests.test_layout_quality_report -v`

Expected: missing issue ranking.

- [ ] **Step 3: Implement issues and HTML**

Generate `report.json`, `index.html`, comparison/overview SVGs, per-variant
images, spacing maps, issue zooms, effective config, and validation.

- [ ] **Step 4: Add API contract test**

Assert direct `LayoutConfig()` keeps fixed spacing and topology
`ConfigResolver.resolve` enables adaptive spacing.

- [ ] **Step 5: Run GREEN**

Run:

```powershell
py -3.14 -m unittest tests.test_layout_quality_report tests.test_config_resolver -v
```

Expected: all pass.

### Task 7: Real-Circuit Acceptance Run

**Files:**
- Generate: `out/layout-quality/final/`

- [ ] **Step 1: Run builtins**

Run simple chain, fanout, MUX8, ripple4, register bank, full adder, and bit
operations through the four-variant observatory.

- [ ] **Step 2: Run RTL cases**

Run Counter/FSM, Full ALU, and 512-bit ALU. Run RV32I in availability/fallback
mode if topology cannot independently complete.

- [ ] **Step 3: Verify artifacts**

Check DRC/LVS/read-back for every completed variant. Run finite-cycle Icarus
where the case supplies RTL and cycles.

- [ ] **Step 4: Run full regression**

Run:

```powershell
py -3.14 -m unittest discover -s tests -p 'test_*.py'
```

Expected: all existing and new tests pass.

- [ ] **Step 5: Inspect report**

Open the generated comparison, overview, role, spacing, and issue SVGs. Confirm
same-scale panels and explicit fallback/unavailable labels.
