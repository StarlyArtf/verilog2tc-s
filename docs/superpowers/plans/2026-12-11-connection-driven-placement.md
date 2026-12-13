# Connection-driven Constructive Placement Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a parallel `constructive` layout mode whose component coordinates come from placed pins, legal local routes, occupancy, and bounded beam search.

**Architecture:** Add a copyable placement state, pin-derived candidates, transactional local routing, and finite beam search. Keep semantic layout and all DRC/LVS/serialization code unchanged; constructive mode is selected through the existing route pipeline.

**Tech Stack:** Python 3.10+, existing footprint/pin geometry, TC-IR, channel router for final routing, unittest.

**Spec:** User-provided "实现 Connection-driven Constructive Placement".

## Global Constraints

- Do not remove or weaken `semantic`; add `constructive` alongside it.
- Component positions must originate from real placed pins, not global index/layer grids.
- Trial placement must include trial routing and reject invalid local geometry.
- Search budgets, beam width, frontier choices and candidate counts are finite.
- Every committed state must remain electrically complete and rollback-safe.
- Existing DRC/LVS, serializer, hierarchy, and software equivalence checks remain authoritative.
- Abstract skeleton reservations must never be exported as real wires.

## Review Focus

- Multi-pin components must consider every placed connection, not only the first.
- A locally short candidate may be rejected when it blocks future pin access.
- Rollback must remove components, wires, pins and occupancy reservations.
- Beam states with the same placed set must not flood the beam with near-duplicates.
- Large designs must have an explicit, measurable fallback rather than unbounded search.

### Task 1: Placement State, Pin Candidates and Trial Routing

**Files:**
- Create: `verilog2tc/tc_constructive.py`
- Test: `tests/test_constructive_layout.py`

**Interfaces:**
- Produces: `PlacementState`, `generate_pin_candidates(state, component)`, `evaluate_candidate(state, component, candidate)`
- Produces: `construct_layout(graph, config, beam_width=4) -> ConstructiveResult`

- [ ] Add failing tests for single-pin coordinate derivation, rotated pin alignment, multi-pin candidates and failed transaction rollback.
- [ ] Implement footprint-aware candidate generation using placed pins and legal rotations.
- [ ] Implement transactional local routing using Straight/L/Z then bounded A*.
- [ ] Validate occupancy and connectivity before committing a candidate.

### Task 2: Frontieer and Beam Search

**Files:**
- Modify: `verilog2tc/tc_constructive.py`
- Test: `tests/test_constructive_layout.py`

**Interfaces:**
- Produces `select_frontier(state)` and deterministic beam ranking.

- [ ] Add failing tests for connection-priority frontier selection and deterministic output.
- [ ] Rank frontier nodes by placed pin weight, structure completion and placement freedom.
- [ ] Expand only a bounded number of frontier/candidate combinations.
- [ ] Deduplicate equivalent states and preserve diverse parent anchors.

### Task 3: Route Integration and Debug Trace

**Files:**
- Modify: `verilog2tc/tc_route.py`
- Modify: `verilog2tc/cli.py`
- Modify: `verilog2tc/tc_layout_debug.py`
- Test: `tests/test_semantic_layout.py`

**Interfaces:**
- Adds `layout="constructive"` and CLI `--layout constructive`.
- Writes `placement_decisions.json`, `constructive_trace.json`, and constructive stage SVGs.

- [ ] Add failing tests for constructive route/export and decision records.
- [ ] Integrate constructive candidates into the existing serialization/DRC/LVS path.
- [ ] Record fallback reason and ratio when the constructive budget cannot complete.

### Task 4: Structure-aware and Hierarchical Refinement

**Files:**
- Modify: `verilog2tc/tc_constructive.py`
- Modify: `verilog2tc/tc_hierarchical_layout.py`
- Test: `tests/test_constructive_layout.py`

**Interfaces:**
- Ensure attach, chain, carry/repeat, MUX and register-bank placements retain mandatory invariants.

- [ ] Add failing structure-preservation tests.
- [ ] Seed anchors and frontiers from the existing structure tree.
- [ ] Reproduce verified repeat/carry geometry and translate rigid macros.
- [ ] Use constructive placement per hierarchical module only after local tests pass.

### Task 5: Real Design Validation

**Files:**
- Generate: `out/constructive/`
- Update: `docs/semantic-layout.md`

- [ ] Run Full ALU and Counter/FSM first.
- [ ] Run RV32I flat and hierarchical only after local suites pass.
- [ ] Verify DRC/LVS and software equivalence.
- [ ] Compare semantic/structure-preserving/constructive metrics and report explicit fallback coverage and unverified game behavior.
