# Topology-Driven Hybrid Layout Specification

## Goal

Make Verilog2TC choose space from the circuit topology instead of making the
circuit conform to a globally preallocated floorplan.

The new experimental `topology` mode recursively combines three strategies:

- Unstructured combinational logic is placed from real pins, existing
  same-net geometry, and transactional local routing.
- Recognized regular structures keep bit order, repetition, and necessary
  adjacency while allowing compact variable spacing.
- Complex designs use only genuinely shared, cross-region, or organizing nets
  as signal skeletons, then place consumer clusters near those skeletons.

`semantic` remains the default and the failure baseline.

## Hard Constraints

- Generated coordinates, footprints, pins, and wires must remain representable
  by the TC v16 format.
- Every candidate must pass geometry DRC, read-back LVS, and v16 round trip.
- Existing electrical connections may not be added, removed, or reordered.
- Abstract skeleton guides are never serialized as wires.
- Search must be finite and deterministic.
- No test-circuit names or coordinates may be special-cased.

## Network Analysis

Every driven net records:

- driver, sinks, fan-out, width, role, feedback status;
- sink-node set and consumer-set similarity;
- number of regions crossed and locality score;
- whether it belongs to a repeated bit group;
- whether it is important enough to become a signal skeleton.

Exact consumer sets or sets with Jaccard similarity of at least `0.75` and
the same width form candidate shared groups. A small subset is not
automatically merged with a larger consumer set.

## Signal Geometry

The layout owns mutable signal geometry derived from real wires:

- net id and corresponding TCP net identity;
- a longest trunk and branch segments;
- connected terminals, junctions, and legal access points;
- occupied cells and bounds;
- extension, translation, and local reroute support through immutable
  replacement records.

Skeleton candidates are rebuilt after placement and routing changes. They are
not permanently reserved empty channels.

## Adaptive Placement

The topology engine selects a local strategy from local evidence:

1. Place boundary ports and fixed decoder-pad groups.
2. Seed anchors from state, wide data, outputs, and recognized structures.
3. For a flexible component, generate candidates from placed connected pins,
   existing same-net access points, local free gaps, and only then expansion.
4. Trial-place inside a copy-on-write state and route every incident connection.
5. Score actual incremental wire length, bends, crossings, access blockage,
   area growth, and structure deviation.
6. Commit the best bounded candidate or roll it back.
7. For regular structures, materialize their structure grammar with measured
   component footprints and variable row/column gaps.
8. Finish with a bounded complete router, route refinement, and local
   compaction.

## Metrics

The comparison report records:

- bounding-box and component footprint area;
- shared wire length, bends, crossings, and direct connection ratio;
- local dead-space and routing-cell density;
- repeated-structure consistency and mandatory invariant failures;
- runtime, selected strategy, DRC, LVS, and equivalence when available.

## Verification Circuits

- simple combinational chain;
- fan-out and consumer-set sharing;
- full adder and multi-bit ripple carry;
- MUX tree;
- register bank;
- ALU and state machine;
- RV32I as a scale and fallback test.

