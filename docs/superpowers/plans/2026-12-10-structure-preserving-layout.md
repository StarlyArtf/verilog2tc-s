# Structure-Preserving Semantic Layout Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace leaf-level matrix compaction with topology-driven macro placement that preserves recognized structures and improves the honesty of candidate scoring.

**Architecture:** Keep the existing recognizer, grammar, routers, DRC/LVS, serializer, and hierarchy exporter. Add geometry invariants, a connectivity-driven macro planner, and a structure-preserving legalizer; feed their metrics into candidate selection and stage diagnostics.

**Tech Stack:** Python 3.10+, existing TC-IR/netlist model, unittest, existing SVG writer.

**Spec:** User-provided "重构现有 Semantic Layout 的几何规划与结构保持机制".

## Global Constraints

- Do not reimplement working structure recognition, routing, DRC/LVS, or serialization.
- Never add or remove electrical connections while optimizing geometry.
- Every final candidate must pass DRC and read-back LVS.
- Integer coordinates and component footprints remain hard constraints.
- Rigid structures preserve normalized internal relative positions.
- Low-confidence degradation must be recorded, never silent.
- Existing flat and hierarchical export must continue to work.

## Review Focus

- Compact mode must not flatten carry slices, register banks, MUX trees, or repeated regions.
- Macro placement must react to real net connections rather than aspect ratio alone.
- Feedback and control regions must not be silently absorbed into arbitrary grid cells.
- Route failures after placement must trigger local refinement or rejection, not unbounded search expansion.
- Area selection must not override a structurally superior legal candidate merely because a matrix-like candidate is smaller.

### Task 1: Geometry Invariants and Structure-Preserving Compaction

**Files:**
- Create: `verilog2tc/tc_layout_invariants.py`
- Modify: `verilog2tc/tc_floorplan.py`
- Test: `tests/test_semantic_layout.py`

**Interfaces:**
- Produces: `check_invariants(graph, recognition, slots) -> list[InvariantResult]`
- Produces: `plan(..., compact=True)` returns a legal Floorplan that preserves mandatory normalized offsets.

- [ ] Add failing tests proving compact carry slices retain equal offsets and chains remain monotonic.
- [ ] Run the tests and verify the current dense leaf matrix fails.
- [ ] Replace the `(y,x)` leaf reindex with group translation and constraint-graph spacing compression.
- [ ] Check mandatory invariants after compaction and reject/revert violations.
- [ ] Run semantic and full test suites.

### Task 2: Connectivity-Driven Macro Placement

**Files:**
- Create: `verilog2tc/tc_macro_plan.py`
- Modify: `verilog2tc/tc_floorplan.py`
- Test: `tests/test_semantic_layout.py`

**Interfaces:**
- Produces: `place_macros(graph, recognition, boxes, orientation) -> Box`
- Consumes: child `Grammar.layout()` boxes and real `Net` connections.

- [ ] Add failing tests showing macro order follows a connected data-flow edge rather than arbitrary column size.
- [ ] Build macro connectivity from real driver/load nets, excluding clock/reset noise.
- [ ] Place macros by dependency levels, weighted-median port offsets, control/feedback lanes, and adaptive gaps.
- [ ] Keep aspect ratio and shelf packing only inside flexible regions.
- [ ] Run the full suite.

### Task 3: Structure-Aware Metrics and Candidate Selection

**Files:**
- Modify: `verilog2tc/tc_semantic_metrics.py`
- Modify: `verilog2tc/tc_route.py`
- Test: `tests/test_semantic_layout.py`

**Interfaces:**
- Produces metrics for invariant violations, rigid deformation, critical pin alignment, macro locality, recursive whitespace, and skeleton deviation.

- [ ] Add failing tests for mandatory-invariant candidate rejection.
- [ ] Include invariant and structure metrics in candidate evaluation.
- [ ] Restrict the area guard to compact candidates that satisfy mandatory invariants.
- [ ] Run the full suite.

### Task 4: Stage Diagnostics and Routing Skeleton

**Files:**
- Modify: `verilog2tc/tc_layout_debug.py`
- Modify: `verilog2tc/tc_floorplan.py`
- Test: `tests/test_semantic_layout.py`

**Interfaces:**
- Produces stage SVGs and `placement_constraints.json` records for skeleton spines and macro regions.

- [ ] Add failing assertions for `stage_structure.svg`, `stage_floorplan.svg`, `stage_compact.svg`, and `stage_routed.svg`.
- [ ] Write stage views from recognition, relative placement, legalized slots, and final routed board.
- [ ] Record data, control, fan-out, feedback, and inter-region skeleton guides from real nets.
- [ ] Run the full suite.

### Task 5: Real Design Verification and Comparison

**Files:**
- Generate: `out/structure-preserving/`
- Update: `docs/semantic-layout.md`

- [ ] Run unit and end-to-end tests.
- [ ] Regenerate Full ALU, Counter/FSM, and RV32I semantic artifacts.
- [ ] Verify Icarus/TC-IR/read-back equivalence where applicable.
- [ ] Export and test the semantic hierarchical RV32I package.
- [ ] Report structure metrics, routing metrics, area, runtime, and unverified game behaviors.
