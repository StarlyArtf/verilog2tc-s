# Generative Topology Pattern Layout Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use
> superpowers:executing-plans to implement this plan task-by-task. Steps use
> checkbox (`- [ ]`) syntax for tracking.

**Goal:** Generate initial topology layout from recognized Chain, Fork, Join,
Repeat, Attach, Loop, Fork-join, Spine, and Bundle patterns.

**Architecture:** Add a pattern layer over existing recognition, generate
pattern-owned geometry candidates from real footprints and pins, trial-route
them transactionally, and feed the selected candidate into the existing final
routing and validation pipeline.

**Tech Stack:** Existing TC-IR, structure recognition, network topology,
MazeRouter, SpacingPlan, observatory, DRC/LVS/read-back/Icarus.

**Spec:** `docs/superpowers/specs/2026-12-11-topology-pattern-layout-design.md`

## Global Constraints

- Freeze configuration schema.
- Do not implement recursive physical Macro layout.
- Do not raise RV32I flat-search budget.
- Do not key geometry on circuit names, IDs, or fixed coordinates.
- Keep stage-1 metric definitions unchanged.
- Existing 198 tests remain green.

## Review Focus

- A fork with one net and nine sinks must not become a long spine solely because
  fanout is high.
- A MUX tree candidate must own MUX nodes before generic pin refinement moves
  them.
- Nonuniform spacing must not alter a rigid repeat pitch.
- Pattern overlap must not assign one node to two movable owners.

---

### Task 1: Pattern Extraction and Ownership

**Files:**
- Create: `verilog2tc/tc_topology_patterns.py`
- Create: `tests/test_topology_patterns.py`

**Interfaces:**
- Produces: `TopologyPattern`
- Produces: `extract_topology_patterns(graph, recognition, topology) -> tuple[TopologyPattern, ...]`
- Produces: `resolve_pattern_ownership(patterns) -> dict[int, str]`

- [x] **Step 1: Write failing tests for all nine pattern kinds and conflicts**

Use existing recognized structures plus fanout, bundle, and feedback fixtures.
Assert node ownership is unique and boundary nets remain shared.

- [x] **Step 2: Run RED**

Run: `py -3.14 -m unittest tests.test_topology_patterns -v`

Expected: missing module.

- [x] **Step 3: Implement extraction over existing analyzers**

Reuse `Recognition`, `NetworkTopology`, structure hints, logical buses, and
existing net roles. Do not rescan circuit structures independently.

- [x] **Step 4: Implement deterministic conflict resolution**

Resolve movable ownership by kind priority, confidence, node count, and stable
pattern ID.

- [x] **Step 5: Run GREEN**

Run: `py -3.14 -m unittest tests.test_topology_patterns -v`

Expected: all pass.

### Batch 2: First Layout Batch, Chain/Fork/Join

**Files:**
- Create: `verilog2tc/tc_pattern_layout.py`
- Modify: `verilog2tc/tc_topology_layout.py`
- Create: `tests/test_pattern_layout.py`

**Interfaces:**
- Produces: `PatternCandidate`
- Produces: `generate_pattern_candidates(graph, patterns, ownership, config) -> tuple[PatternCandidate, ...]`
- `layout_topology` records candidate metrics and selected pattern.

- [x] **Step 1: Write failing coordinate and selection tests**

Assert:

- Fork emits at least three distinct geometry variants.
- Two-sided/grid Fork uses a shorter vertical span and multiple consumer
  columns.
- MUX tree positions are derived from recognized level/branch relations.
- Join grows from the actual convergence root.
- candidates use real footprints and are rejected on collision/route failure.

- [x] **Step 2: Run RED**

Run: `py -3.14 -m unittest tests.test_pattern_layout -v`

Expected: missing candidate generator.

- [x] **Step 3: Implement Chain candidates**

Generate horizontal, folded, and reverse-anchored sequences.

- [x] **Step 4: Implement Fork candidates**

Generate compact one-sided, two-sided, and balanced grid trees with actual pin
alignment and bounded spine lengths.

- [x] **Step 5: Implement Join/MUX candidates**

Generate symmetric, asymmetric root-first, and MUX-level geometries from
recognized relations.

- [x] **Step 6: Integrate candidate competition**

Trial-route candidates, record metrics/rejections, and select a valid candidate
before final routing/refinement.

- [x] **Step 7: Run GREEN**

Run: `py -3.14 -m unittest tests.test_pattern_layout tests.test_topology_layout -v`

Expected: all pass.

### Batch 3: Repeat/Attach/Loop

**Files:**
- Modify: `verilog2tc/tc_pattern_layout.py`
- Modify: `verilog2tc/tc_topology_layout.py`
- Modify: `verilog2tc/tc_spacing.py`
- Modify: `tests/test_pattern_layout.py`
- Modify: `tests/test_adaptive_spacing.py`

**Interfaces:**
- Pattern candidates for `repeat`, `attach`, and `loop`.
- Rigid pattern spacing preserves internal pitch.

- [x] **Step 1: Write failing rigid-pitch and behavioral tests**

Assert adaptive spacing cannot change internal register-bank pitch or carry-slice
shape. Attach remains adjacent to its service target. Loop feedback is outside
the local loop core.

Also assert that one shared register pitch updates all intervals together, one
replicated slice geometry updates all slices, a local congested elastic boundary
can expand without changing internal geometry, and expanding one rigid pattern
does not alter an unrelated pattern's pitch.

- [x] **Step 2: Run RED**

Run: `py -3.14 -m unittest tests.test_pattern_layout tests.test_adaptive_spacing -v`

Expected: adaptive rigid failures or missing candidates.

- [x] **Step 3: Implement rigid repeat/carry/register candidates**

Place a verified representative slice/group, then copy it while preserving
boundary relations.

- [x] **Step 4: Implement Attach and Loop candidates**

Grow auxiliary nodes around their service target and update cones around
state/feedback anchors.

- [x] **Step 5: Restrict spacing inside rigid patterns**

Require equal internal pitch; allow adaptive spacing only at external pattern
boundaries. Roll back any expansion that violates invariants.

Represent these as pattern-owned runtime geometry variables:

- independent
- shared pitch
- replicated geometry
- rigid group
- elastic boundary

Spacing trace records variable scope, owners, before/after values, and invariant
results.

- [x] **Step 6: Run GREEN**

Run: `py -3.14 -m unittest tests.test_pattern_layout tests.test_adaptive_spacing tests.test_topology_compaction -v`

Expected: Register Bank and Ripple adaptive candidates complete or fail with a
specific physical reason.

### Batch 4: Fork-join/Spine/Bundle

**Files:**
- Modify: `verilog2tc/tc_topology_patterns.py`
- Modify: `verilog2tc/tc_pattern_layout.py`
- Modify: `verilog2tc/tc_network_topology.py`
- Modify: `tests/test_pattern_layout.py`
- Modify: `tests/test_network_topology.py`

**Interfaces:**
- Fork-join row/column candidates.
- Spine candidate scope and short/local/backbone variants.
- Bundle ordered-lane candidates.

- [x] **Step 1: Write failing shared-line candidate tests**

Assert a local fanout does not automatically select a long backbone, bundle
lanes preserve order, and fork-join branch rows align to entry/exit pins.

- [x] **Step 2: Run RED**

Run: `py -3.14 -m unittest tests.test_pattern_layout tests.test_network_topology -v`

Expected: missing shared-line generation.

- [x] **Step 3: Implement local/shared candidate geometries**

Generate parallel branch rows, short spines, and bounded bundle lanes.

- [x] **Step 4: Add skeleton scope selection**

Prefer compact local trees for local fanout; reserve architectural backbone for
shared/cross-region organization.

- [x] **Step 5: Run GREEN**

Run: `py -3.14 -m unittest tests.test_pattern_layout tests.test_network_topology tests.test_topology_layout -v`

Expected: all pass.

### Task 5: Three-Batch Real-Circuit Acceptance

**Files:**
- Generate: `out/topology-patterns/`

- [x] **Step 1: Run batch 1 comparisons**

Use Chain, Fanout, and MUX8 with identical config, seed, and observer budgets.

- [x] **Step 2: Run batch 2 comparisons**

Use Register Bank, Ripple Carry, and Counter/FSM.

- [x] **Step 3: Run batch 3 comparisons**

Use Bitops and Wide ALU. Confirm Wide ALU adaptive/shared behavior remains.

- [x] **Step 4: Run unseen structural analogs**

Add at least one new fanout, one new mux tree, and one new repeated structure not
used for tuning.

- [x] **Step 5: Run full regression**

Run:

```powershell
py -3.14 -m unittest discover -s tests -p 'test_*.py'
```

Expected: all existing and new tests pass.

- [x] **Step 6: Verify physical artifacts**

Run DRC, v16 read-back LVS, and finite-cycle Icarus simulation where applicable.
Record unavailable/fallback cases without improving them artificially.
