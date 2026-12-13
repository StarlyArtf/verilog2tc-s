# Topology-Driven Hybrid Layout Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a runnable `topology` layout mode that derives compact local placement and shared signal geometry from real net topology while preserving `semantic` as the validated fallback.

**Architecture:** Add a read-only network-topology profiler, mutable signal-skeleton geometry, and a recursive adaptive layout engine. Small flexible regions use transactionally routed pin-driven placement; recognized structures use measured-footprint structural materialization with variable gaps; complex regions use only shared organizing nets as skeletons. Integrate the results through the existing DRC/LVS/v16 export path and compare against semantic.

**Tech Stack:** Python 3.14, existing TC-IR, recognition, footprint/pin geometry, `PlacementState`, `MazeRouter`, unittest, Yosys.

**Spec:** `docs/topology-layout-spec.md`

## Global Constraints

- `semantic` remains the default and the fallback for `topology`.
- No test-circuit names, labels, or coordinates may be special-cased.
- Every committed candidate passes DRC, read-back LVS, and v16 serialization.
- Skeleton guides never become exported wires unless routed through a real net.
- Beam/local-search budgets, candidate counts, and expansion limits are finite.
- Existing tests and output formats continue to work.
- Coordinates use TC integer grid and verified footprints/pins only.

## Review Focus

- Nets with identical consumer sets but different roles must not be merged if their physical organization differs.
- A downstream component with no placed predecessor must still get a bounded recovery anchor.
- Ports, decoder pins, sequential structures, and repeated slices must not lose hard geometry or ordering constraints.
- Local compaction must roll back when it breaks routing or LVS.
- A too-large topology search must report fallback instead of spending unbounded time or memory.

---

### Task 1: Network Topology Profiles

**Files:**
- Create: `verilog2tc/tc_network_topology.py`
- Test: `tests/test_network_topology.py`

**Interfaces:**
- Consumes: `TCNetlist`, `dict[int, Net]`, `Recognition`.
- Produces: `NetworkProfile`, `NetworkTopology`, `analyze_network_topology(graph, nets, recognition) -> NetworkTopology`.

- [ ] **Step 1: Write failing tests for consumer similarity, skeleton selection, and deterministic ordering**

```python
topology = analyze_network_topology(g, analyze_nets(g), recognize(g))
self.assertEqual(topology.shared_group(a), topology.shared_group(b))
self.assertNotEqual(topology.shared_group(a), topology.shared_group(c))
self.assertTrue(topology.profile(a).skeleton)
self.assertFalse(topology.profile(d).skeleton)
self.assertEqual(topology.groups, analyze_network_topology(g, analyze_nets(g), recognize(g)).groups)
```

- [ ] **Step 2: Run RED**

Run: `python3 -m unittest tests.test_network_topology -v`

Expected: import failure for `tc_network_topology`.

- [ ] **Step 3: Implement immutable profiles, exact consumer grouping, region crossing, locality, repeated-group boost, and deterministic skeleton ranking**

Only shared/cross-region/high-fanout/control/repeated nets become skeletons. Single-consumer local data nets do not.

- [ ] **Step 4: Run GREEN and the full suite**

Run: `python3 -m unittest tests.test_network_topology -v`

Expected: all topology tests pass.

Run: `python3 -m unittest discover -s tests -p 'test_*.py'`

Expected: baseline plus new tests pass.

### Task 2: Mutable Signal Skeleton Geometry

**Files:**
- Create: `verilog2tc/tc_signal_geometry.py`
- Test: `tests/test_signal_geometry.py`

**Interfaces:**
- Consumes: routed wires, `dict[int, Net]`, `NetworkTopology`.
- Produces: `SignalSegment`, `SignalSkeleton`, `SkeletonMap`, `build_skeletons(wires, nets, topology) -> SkeletonMap`.

- [ ] **Step 1: Write failing tests for trunk detection, branch detection, access points, occupied cells, and translation**

```python
skeletons = build_skeletons(wires, nets, topology)
bone = skeletons[a]
self.assertEqual(bone.trunk, ((3, 0), (30, 0)))
self.assertIn((20, 0), bone.access_points)
self.assertIn((3, 0), bone.connected_pins)
self.assertEqual(bone.translate(5, 2).bounds[0], bone.bounds[0] + 5)
self.assertTrue(bone.occupied)
```

- [ ] **Step 2: Run RED**

Run: `python3 -m unittest tests.test_signal_geometry -v`

Expected: module missing.

- [ ] **Step 3: Implement skeletons from actual net-owned segments**

Use the longest segment as the trunk, retain all branch segments, and expose access points at terminals and junctions. Do not invent unreachable geometry.

- [ ] **Step 4: Run GREEN**

Run: `python3 -m unittest tests.test_signal_geometry -v`

Expected: all signal geometry tests pass.

### Task 3: Adaptive Topology Layout Engine

**Files:**
- Create: `verilog2tc/tc_topology_layout.py`
- Modify: `verilog2tc/tc_constructive.py` only if a reusable state helper is required
- Test: `tests/test_topology_layout.py`

**Interfaces:**
- Consumes: Task 1 topology, Task 2 skeletons, `plan()`, `PlacementState`, `MazeRouter`.
- Produces:
  - `materialize_floorplan(graph, floorplan, topology, *, min_gap=1) -> dict[int, tuple[int, int]]`
  - `layout_topology(graph, config=None, *, max_expansions=12000) -> TopologyLayoutResult`

- [ ] **Step 1: Write failing tests for compact materialization and local pin-driven placement**

```python
positions = materialize_floorplan(g, floorplan, topology)
self.assertLess(area_of(positions), semantic_area)
self.assertTrue(no_body_collisions(g, positions))

result = layout_topology(simple_chain_graph())
self.assertEqual(set(result.positions), set(range(len(g.nodes))))
self.assertLess(result.metrics["collisions"], 1)
self.assertGreater(result.metrics["direct_pin_connections"], 0)
```

- [ ] **Step 2: Run RED**

Run: `python3 -m unittest tests.test_topology_layout -v`

Expected: module missing.

- [ ] **Step 3: Implement adaptive placement**

For flexible small regions, generate bounded candidates from placed incident pins and existing same-net wire points. Evaluate with transactional incident routing. Preserve structure by choosing measured offsets from the compact structure floorplan. For larger designs, materialize structural columns with measured footprint widths/heights and local gaps, then use only topology-selected skeleton nets to organize macro positions.

- [ ] **Step 4: Implement bounded fallback and local compaction**

If no pin-driven completion exists, recover at the next compact structural slot. Any local slide/compression must reroute and validate the complete affected board before acceptance.

- [ ] **Step 5: Run GREEN**

Run: `python3 -m unittest tests.test_topology_layout -v`

Expected: simple chain, fan-out, carry, MUX, register bank, and bounded-budget tests pass.

### Task 4: Route Pipeline, CLI, and Diagnostics

**Files:**
- Modify: `verilog2tc/tc_route.py`
- Modify: `verilog2tc/cli.py`
- Modify: `verilog2tc/tc_layout_debug.py`
- Test: `tests/test_topology_layout.py`
- Test: `tests/test_cli_shortcuts.py`

**Interfaces:**
- Consumes: `layout_topology`.
- Produces: `layout="topology"`, CLI `--layout topology`, `topology_trace.json`, and topology preview stages.

- [ ] **Step 1: Write failing integration tests**

```python
blob, stats = route_and_emit(g, layout="topology", verbose=False, debug=debug)
self.assertEqual(stats["layout"], "topology-adaptive")
self.assertEqual(debug["metrics"]["unconnected_pins"], 0)
self.assertTrue(debug["topology"]["profiles"])
self.assertIn("topology_trace.json", written_names)
```

- [ ] **Step 2: Run RED**

Run: `python3 -m unittest tests.test_topology_layout.TopologyIntegrationTests -v`

Expected: unknown layout or missing trace.

- [ ] **Step 3: Integrate a topology candidate and semantic fallback**

Add `topology` to accepted choices and candidate selection. On topology failure, record the error and continue with the existing semantic candidates. Keep final DRC/LVS/v16 validation authoritative.

- [ ] **Step 4: Add debug records and SVG stages**

Write `topology_trace.json`, `skeletons.json`, and `stage_topology.svg`; overlay only topology-selected skeletons.

- [ ] **Step 5: Run GREEN**

Run: `python3 -m unittest tests.test_topology_layout -v tests.test_cli_shortcuts -v`

Expected: all integration tests pass.

### Task 5: Comparative Validation and Documentation

**Files:**
- Create: `tools/benchmark_topology_layout.py`
- Modify: `docs/semantic-layout.md`
- Modify: `README.md`
- Generate: `out/topology/`

**Interfaces:**
- Consumes: public `route_and_emit`.
- Produces: per-design semantic/topology metrics and SVG previews.

- [ ] **Step 1: Add a deterministic comparison runner**

For each available design, compile both `semantic` and `topology`, assert DRC/LVS through `route_and_emit`, and record area, wire length, bends, crossings, pin alignment, dead space, runtime, fallback, and equivalence when Icarus is installed.

- [ ] **Step 2: Run representative tests**

Run: `python3 -m unittest tests.test_topology_layout -v`

Expected: simple combination, fan-out, ripple carry, MUX tree, register bank, and bounded large-design fallback tests pass.

- [ ] **Step 3: Run Yosys circuits**

Run: `python3 tools/benchmark_topology_layout.py --output out/topology`

Expected: JSON and SVG outputs are written; passes and fallbacks are explicit.

- [ ] **Step 4: Run the complete suite**

Run: `python3 -m unittest discover -s tests -p 'test_*.py'`

Expected: zero failures.

- [ ] **Step 5: Document actual results and limitations**

Document only measured improvements. State which designs used structural materialization, pin-driven placement, skeleton organization, or semantic fallback.

### Task 6: Active Pre-Placement Skeletons and Behavior Tests

**Files:**
- Modify: `verilog2tc/tc_signal_geometry.py`
- Modify: `verilog2tc/tc_topology_layout.py`
- Modify: `verilog2tc/tc_layout_debug.py`
- Test: `tests/test_skeleton_driven_layout.py`
- Test: `tests/test_topology_layout.py`

**Interfaces:**
- Produces: `PlannedSkeleton`, pre-consumer skeleton events, multi-skeleton
  candidate generation, collision-free lane repair, final skeleton routing
  seeds, and process-stage SVGs.

- [x] **Step 1: Write behavior tests before implementation**

Tests assert pin growth without `plan()`, skeleton creation before consumers,
shared consumer groups, two-trunk access, pitch-dependent candidates,
demand-driven extension, point-to-point exclusion, bus order, and the RV32I
scale guard.

- [x] **Step 2: Implement active skeleton placement**

Planned skeletons are created before consumers and evolve through attach,
extend, retarget, and collision-free lane movement.

- [x] **Step 3: Feed final skeletons into routing**

Final planned geometry is converted to net-owned seed wires and supplied to
MazeRouter. Seeded routing is validated; if it fails, an unseeded route is
tried before topology-channel fallback.

- [x] **Step 4: Add process diagnostics**

Write netlist, key-net, initial-skeleton, candidate, functional-fill, and
skeleton-adjustment SVGs plus topology trace and skeleton JSON.

- [x] **Step 5: Verify behavior and measurements**

Run the behavior tests, full suite, built-in comparison suite, real Verilog
benchmarks, and the RV32I scale probe. Record quality regressions explicitly.

