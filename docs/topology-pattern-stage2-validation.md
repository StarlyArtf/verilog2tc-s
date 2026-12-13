# Topology Pattern Stage 2 Validation

## Root Causes Confirmed

- Fanout: one physical network has no `shared_group`; the old skeleton planner
  therefore selected a vertical trunk, and output grouping placed all nine ports
  in one column.
- MUX8: recognized MUX relations constrained validity but did not generate the
  initial tree. Generic pin refinement moved individual MUX nodes afterward.
- Register Bank: adaptive boundary spacing changed internal pitch and violated
  `uniform_pitch`.
- Ripple Carry: adaptive spacing changed slice offsets and violated
  `equal_slice_geometry`.
- Register Bank and Ripple Carry exposed a shared-variable scope mismatch:
  spacing expansion was boundary-local while the hard invariant applied to the
  whole repeated structure.
- Bitops: the shared input fork consumers were ordered independently of their
  downstream destinations, leaving avoidable crossings.

## Batch 1: Chain, Fork, Join

The layout now generates Chain, Fork, and MUX/Join candidates before final
routing. Candidates use real footprints and pins. Port-invalid compact grids are
rejected by the existing port-boundary check.

| Case | Before | After |
| --- | --- | --- |
| Chain | area 174, length 19 | area 174, length 19; compact pin-growth retained |
| Fanout | area 1,104, length 77, 2 turns | area 897, length 66, 0 turns |
| MUX8 | area 3,315, length 425, crossings 18 | area 2,890, length 342, crossings 14 |

Fanout still uses one physical output column because topology export enforces
same-x 8x8 output grouping. The bilateral/grid candidates are generated and
recorded as rejected, rather than accepted with illegal port geometry.

Chain topology remains at area 174 and length 19 with 2 turns. Its local and 2D
post-processing variants are unavailable because the existing physical check
reports `ValueError: Blocked pin escape at (6, 1)`; they are not counted as
successful optimization stages.

## Batch 2: Repeat, Attach, Loop

Pattern-scoped spacing variables now preserve rigid geometry:

- Register Bank: shared pitch
- Carry Chain: replicated slice geometry
- Repeat: replicated instance geometry
- Independent logic: independent boundaries

Expansion and contraction are atomic within one runtime geometry scope. One
failed route may trigger an expansion, but every boundary with the same
`scope_id` changes together; unrelated structures keep their own spacing. This
preserves `uniform_pitch` and `equal_slice_geometry` instead of relaxing them.

| Case | Before | After |
| --- | --- | --- |
| Register Bank | whole fallback, area 3,233, length 665, turns 45, crossings 34 | independent, area 3,348, length 521, turns 20, crossings 23 |
| Ripple4 | whole fallback, area 6,540, length 1,352, turns 107, crossings 62 | independent, area 6,592, length 1,350, turns 106, crossings 60 |
| Counter/FSM | local routing fallback, area 1,952, length 472, turns 35, crossings 21 | independent structure; same geometry |

Register Bank and Ripple4 have a small area increase but recover independent
topology completion and materially lower wire length/crossings. Local/2D
post-processing remains available:

- Register Bank local: length 504, crossings 20
- Register Bank 2D: length 472, crossings 18
- Ripple4 local: area 5,562, length 1,304, crossings 56
- Ripple4 2D: area 5,459, length 1,273, crossings 52

Counter/FSM remains independent in the topology stage, but both local and 2D
post-processing are unavailable because the existing physical check reports
`ValueError: Blocked pin escape at (21, 19)`. They are retained as failures,
not silently replaced by another layout.

## Batch 3: Fork-join, Spine, Bundle

Fork/Join candidates now exist for recognized entry/join pairs. Ordered Fork,
Bundle, and Spine local candidates reorder consumers only against their actual
downstream pin positions and are trial-routed before selection.

| Case | Before | After |
| --- | --- | --- |
| Bitops | area 2,204, length 602, turns 46, crossings 58 | area 2,320, length 636, turns 70, crossings 55 |
| Wide ALU | area 4,895, length 1,518, turns 102, crossings 108 | unchanged |

Bitops traded +5.3% area, +5.6% wire length and 24 more turns for 3 fewer
crossings. Wide ALU retains its adaptive spacing and shared-line organization;
unsafe local reordering attempts were rejected by trial routing.

Bitops local/2D post-processing is unavailable because the connected topology
board does not have a legal pin escape at `(13, -11)`. Wide ALU completes with
`local_routing_fallback`; its independent topology result is preserved, while
local/2D report 97/95 crossings and no whole-circuit fallback.

## Validation

- DRC and v16 read-back LVS pass for every completed artifact.
- Counter/FSM, Bitops and Wide ALU pass 200-cycle Icarus finite simulation.
- The report explicitly labels these as `finite_cycle_simulation`, not formal
  equivalence.
- Unseen five-way fanout, 4:1 MUX, and 3-bit ripple fixtures exercise the same
  generic rules without circuit-name special cases.
- Shared-scope expansion, independent-scope isolation, rigid register pitch,
  replicated carry geometry, Fanout candidates, MUX subtree organization and
  output-port legality have behavior-level tests.
- Full regression: 224 tests pass.

## Reports

- [Batch 1: Chain, Fanout, MUX8](../out/layout-quality/stage2-batch1-final/index.html)
- [Batch 2: Register Bank, Ripple4, Counter](../out/layout-quality/stage2-batch2-scope-final/index.html)
- [Batch 3: Bitops, Wide ALU](../out/layout-quality/stage2-batch3-final/index.html)

## Chain, Attach and constraint scope

[Role classification, local geometry and stage 1 readback comparison](stage2-chain-attach.md)
