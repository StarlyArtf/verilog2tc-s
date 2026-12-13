# Architecture-aware Schematic Layout

> Historical design notes. The standalone `semantic` and `constructive` modes have been removed. Current exports default to `auto`. Shared structure detection and floorplanning remain available internally. See the [current CLI](../README.md) for usage.

## Pipeline

1. Retain RTL cell origin, RTL net aliases, bit slices, instance paths, and optional `tc_group` / `tc_role` hints.
2. Build a pin-aware hypergraph and recognize full-adder slices, carry chains, MUX trees, register banks, repeated port-labelled regions, chains, fan-out, fork-join, and feedback.
3. Resolve overlapping candidates into one recursive structure tree. Every real component has one leaf owner; recognition never rewrites the netlist.
4. Lay out each recognized structure with its own grammar: sequence, repeat, tree, parallel, attach, feedback, register pitch, and local DAG fallback.
5. Generate wide and tall structure floorplans. Recognized functional regions are placed as connectivity-ordered Macro Blocks; only flexible, unrecognized regions may use dense local packing.
6. Route channel candidates, plus a post-structure maze candidate for small circuits. Every candidate is checked by geometry DRC and read-back LVS before selection.
7. Reject candidates that violate mandatory structure invariants. Select the remaining candidates by semantic integrity first, routing clarity second, and area third.

## Representative Results

The previous semantic results are under `out/semantic_final/`; structure-preserving results are under `out/structure_preserving/`.

| Design | Previous area | New area | Previous crossings | New crossings | Selected candidate |
| --- | ---: | ---: | ---: | ---: | --- |
| `full_alu` | 37,734 | 51,362 | 1,061 | 788 | `semantic-wide+packed+refine` |
| `counter_fsm` | 2,400 | 3,672 | 97 | 50 | `semantic-tall+packed+maze` |
| `rv32i` | 1,037,841 | 3,002,170 | 98,072 | 66,946 | `semantic-wide+packed+refine` |

The new selection intentionally gives up some compactness. RV32I structure fragmentation falls from `0.673` to `0.354`, repeated-structure inconsistency from `0.021` to `0`, and crossings decrease by about 32%. Counter/FSM fragmentation falls from `0.426` to `0.125`. This is a structural-quality tradeoff, not an assertion that every new layout is smaller.

Recognized structures in the final RV32I artifact include 31 repeated functional regions, one 31-bit register bank, seven MUX trees, 76 chains, two feedback regions, and five fan-out regions.

## Verification

- Unit and layout regression suite: 47 tests passed.
- The repository end-to-end runner passed all three designs and 37 native TC primitive kinds.
- `full_alu`: 200 cycles matched among Icarus Verilog, pre-route TC-IR, and reconstructed `circuit.data`.
- `bitops_unit`: 200 cycles matched among Icarus Verilog, pre-route TC-IR, and reconstructed `circuit.data`.
- `counter_fsm`: 200 cycles matched among Icarus Verilog, pre-route TC-IR, and reconstructed `circuit.data`.
- `rv32i`: the instruction/trap testbench passed, and reconstructed `circuit.data` matched pre-route TC-IR for 200 random stateful cycles across 7 outputs.
- Every final artifact has zero DRC/LVS errors according to its `validation.json`.

## Debug Artifacts

Use `--layout-debug --routing-debug --export-svg`. Semantic runs write:

- `structure_graph.json`
- `structure_tree.json`
- `placement_constraints.json`
- `semantic_layout.svg`
- `stage_structure.svg`
- `stage_floorplan.svg`
- `stage_compact.svg`
- `stage_routed.svg`
- `layout_metrics.json`
- `area_report.json`
- `preview.svg`

The undecorated final preview remains `preview.svg`; architecture overlays are isolated in `semantic_layout.svg`.
`area_report.json` separates component footprint and routing cells while marking recursive region estimates as overlapping diagnostics that must not be summed.

## Hierarchical Export

Hierarchical packages run semantic layout independently for the top module and every retained Foundry module. Child module pins are reorganized onto the symbol boundary after the internal semantic floorplan, then connected to the parent through DRC-checked A* bridge routes.

`hierarchy.json` includes `top_layout` and a `layout` record for each definition. The latest RV32I package records:

| Module | Selected layout | Size |
| --- | --- | ---: |
| `rv32i_hierarchical` | `semantic-wide+packed+refine+channels` | 697×607 |
| `rv32i_alu` | `semantic-wide+packed+maze+channels` | 237×82 |
| `rv32i_decoder` | `semantic-wide+packed+refine+channels` | 405×198 |
| `rv32i_regfile` | `semantic-wide+refine+channels` | 710×501 |

The hierarchical package is under `out/rv32i-structure-preserving-hierarchical/`.

## Connection-driven Constructive Placement

`--layout constructive` is a separate mode; it does not replace or modify `semantic`.

The engine starts from a high-width/state/output anchor and expands a connectivity frontier. Each next component candidate is derived from real placed pins, enumerated over legal rotations and short escape gaps, then tested in a copy-on-write placement transaction. Straight, L and Z routes are attempted first; bounded A* is used only as a local fallback. A finite beam compares complete trial states by incremental routing cost.

When ordinary connection candidates are exhausted, a clearly recorded bounded free-space recovery may complete otherwise isolated components. Carry slices, repeated regions and register banks are then refined from the recognized structure before final routing.

### Constructive Results

| Design | Structure-preserving area | Constructive area | Previous crossings | Constructive crossings |
| --- | ---: | ---: | ---: | ---: |
| Full Adder | 1,792 | 784 | 7 | 1 |
| 4-bit Carry Chain | 6,136 | 3,685 | 64 | 79 |
| 8:1 MUX | 1,856 | 1,824 | 15 | 10 |
| 8-bit Register Bank | 2,736 | 2,775 | 32 | 77 |
| Full ALU | 51,362 | 8,466 | 788 | 143 |
| Counter/FSM | 3,672 | 3,024 | 50 | 33 |

The Full ALU used 12,098 Beam expansions and five recorded bounded free-space recoveries after exhausting normal connection candidates, then passed 200-cycle Icarus/TC-IR/read-back equivalence. Counter/FSM used no free-space recovery and also passed 200-cycle equivalence.

Standard output is under `out/constructive/`. Each run writes `placement_decisions.json`, `constructive_trace.json`, and constructive stage SVGs.

### Known Constructive Limits

- The current constructor is node-level and has only been completed and equivalence-tested on local structures through Full ALU. RV32I flat constructive search is not yet a practical validated result.
- Trial routing uses a simplified local router; final completeness is still proven by MazeRouter, DRC/LVS and software equivalence.
- Skeleton data influences diagnostics and macro organization, but not every candidate score yet includes a fully active skeleton-capacity term.
- No Turing Complete in-game run has been performed in this round.

## Topology-Driven Active Skeletons

`--layout topology` is an experimental path whose placement search is not
seeded by the semantic floorplan for unstructured combinational logic.

The current engine first profiles pin-aware nets and consumer sets:

- exact or highly similar consumer sets form shared groups;
- only feedback, control, high-fanout, cross-region, or shared-consumer nets
  become organizing skeletons;
- single-consumer point-to-point nets remain local pin connections.

For an unstructured region, source ports are placed first, then
`PlannedSkeleton` objects are created before their consumers:

- shared parallel inputs get separate lanes in one organizing group;
- high-fanout inputs get a vertical trunk with demand-driven extension;
- components are placed from real skeleton access points, with a separate
  `multi_skeleton_access` path for components consuming several trunks;
- local pin growth is used only outside the selected skeleton system;
- after placement, trunks are moved to a nearby collision-free lane and final
  skeleton geometry is offered to MazeRouter as seed geometry; if the seeded
  route fails read-back validation, the same positions are routed unseeded and
  the trace records `maze_unseeded`.

Registers, carry chains, register banks, MUX trees, and verified repeats retain
structured materialization and invariant checks. The trace records
`region_strategies`, `strategy_counts`, `skeletons_created_before_consumers`,
`network_access_decisions`, and `routing_seed_segments` so algorithm behavior
can be audited independently from final area.

### Current Measurements

All values below come from `tools/benchmark_topology_layout.py` and
`tools/benchmark_topology_builtins.py`; topology completed independently
unless fallback is stated.

| Design | Semantic area | Topology area | Semantic length | Topology length | Result |
| --- | ---: | ---: | ---: | ---: | --- |
| Full adder | 2,100 | 735 | n/a | n/a | pin/skeleton placement |
| 4-bit ripple carry | 6,136 | 2,349 | n/a | n/a | repeated structure |
| 8-bit register bank | 2,736 | 2,520 | n/a | n/a | structured |
| 8:1 MUX tree | 1,856 | 2,480 | n/a | n/a | structured, larger |
| Bit operations | 3,264 | 1,881 | 848 | 602 | skeleton + pin growth |
| Counter/FSM | 1,736 | 1,380 | 528 | 490 | sequential structure + pin refinement |

The MUX tree and some fanout/shared-input examples still use more area than
semantic, and bit operations increase crossings from 31 to 58. These are
reported as unresolved quality tradeoffs rather than hidden in a composite
score.

RV32I probes the scale guard at 564 components and returns in about 0.03 s:

```json
{
  "status": "scale_fallback",
  "error": "Topology layout scale guard: flat search is disabled above 220 components; use semantic/channels fallback"
}
```

The full semantic fallback benchmark for RV32I was stopped after exceeding the
interactive validation budget. No claim is made that flat topology placement
currently scales to RV32I.
