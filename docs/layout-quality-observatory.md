# Layout Quality Observatory

The stage-1 observatory measures final, serialized, read-back Turing Complete
boards. It does not alter placement, routing, scoring, SpacingPlan policy, or
recursive Macro behavior.

## Run

```powershell
py -3.14 tools/layout_quality_observatory.py --case chain
py -3.14 tools/layout_quality_observatory.py --case alu --case counter --verify
py -3.14 tools/layout_quality_observatory.py --case rv32i --spacing-comparison
py -3.14 tools/layout_quality_observatory.py --case rv32i --task-timeout 60 --case-timeout 150 --benchmark-timeout 300
```

Use a new output directory. The default is `out/layout-quality/final`.

If interrupted, rerun against the same output directory. Completed
`tasks/<layout>/result.json` and `circuit.data` artifacts are reused. Add
`--force` to rerun completed tasks. A configuration signature guards both case
and task reuse; changing the effective config invalidates stale results.

Execution isolation:

- `--task-timeout`: semantic or topology task budget in seconds
- `--case-timeout`: total budget for one circuit
- `--benchmark-timeout`: total process budget

Each semantic and topology request runs in its own child process. The observer
does not change production search budgets. Timeout kills the child and records
`failure_stage=timeout`; the next task continues if its budget remains.

Built-in cases: `chain`, `fanout`, `shared_consumers`, `full_adder`,
`ripple4`, `mux8`, `register_bank`.

RTL cases: `bitops`, `counter`, `alu`, `wide`, `rv32i`.

## Report Entry Point

Open:

- `out/layout-quality/<run>/index.html`: all cases
- `out/layout-quality/<run>/<case>/index.html`: one case
- `report.json`: machine-readable results

Each case records semantic, topology, topology + local geometry, and topology +
2D compaction. Local and 2D variants share one topology board snapshot.

## Metric Definitions

All final metrics are computed from read-back boards:

- `component_bbox_area`: bounding box of verified component bodies and pins,
  ports included.
- `core_component_bbox_area`: same, ports excluded.
- `full_circuit_bbox_area`: component and actual wire bounding box.
- `component_body_area`: unique component body cells.
- `pin_occupied_area`: unique pin cells.
- `physical_wire_occupied_area`: unique wire cells.
- `total_occupied_area`: union of bodies, pins, and wire cells.
- `physical_wire_length`: same-net unit edges counted once.
- `logical_bit_wire_length`: physical unit edges multiplied by net width.
- `wire_turns`: degree-two orthogonal corners.
- `connection_junctions`: same-net points with more than two adjacent wire
  directions.
- `nonconnected_crossings`: distinct-net horizontal/vertical crossings.

Missing geometry is `null` and appears in `unavailable`; it is not converted to
zero.

## Status Model

The report stores placement, routing, local fallback, whole-circuit fallback,
skeleton retention, post-processing history, and validation independently.

Failure stages include `frontend_failed`, `mapping_failed`,
`placement_failed`, `routing_failed`, `validation_failed`,
`fallback_failed`, `postprocessing_failed`, `timeout`, and
`dependency_unavailable`. Each failed variant also retains the last completed
stage and available fallback chain.

Examples:

- Topology placement with channel routing is a local routing fallback, not a
  whole-circuit fallback.
- Topology selecting semantic or constructive is a whole-circuit fallback.
- Independent post-processing is not run on a whole-circuit fallback.

## Skeleton Retention

Planned skeletons and final read-back skeletons are compared per net:

- `direct_retained`
- `repaired_retained`
- `relocated_retained`
- `discarded`
- `unavailable`

Matching uses same-net unit segments and consumer-access evidence. Similar
geometry without consumer evidence is not counted as retained.

## Spacing Map

`spacing_map.svg` distinguishes:

- actual occupied bodies, pins, and wires
- actual routing demand
- required clearance
- temporary SpacingPlan reservation
- unknown space
- large potential invalid empty area

The map is ordered and non-overlapping for visual use. It is a diagnostic
classification, not a new spacing policy.

## Validation Wording

`--verify -n 200` runs a finite 200-cycle Icarus simulation. The report labels
this `finite_cycle_simulation`; it is not a formal equivalence proof.

## API Contract

Direct `LayoutConfig()` keeps legacy fixed spacing.
`ConfigResolver.resolve(mode="topology").config` enables adaptive topology
spacing. Programmatic callers that bypass the resolver intentionally retain the
fixed-spacing contract.
