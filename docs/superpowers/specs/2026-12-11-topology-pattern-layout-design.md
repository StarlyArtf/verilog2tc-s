# Generative Topology Pattern Layout Design

## Scope

Stage 2 makes recognized local topology generate initial placement candidates.
It does not implement complete recursive physical Macro layout, raise the RV32I
flat-search budget, weaken electrical checks, or add configuration fields.

The stage-1 observatory remains frozen and authoritative.

## Root-Cause Findings

### Fanout

The fanout net has one physical network and no topology shared group.
`_create_planned_skeletons` therefore treats fanout as a vertical spine whenever
there are at least three consumers. `_group_output_ports` then forces all output
components into one right-hand column. The result is a 64-cell-tall single-column
tree: wire length is low, but area and dead space grow sharply.

The issue is not net recognition: the fanout is recognized independently. The
incorrect decision is geometric organization.

### MUX8

The mux tree is recognized correctly from compiler provenance. Because it is a
regular structure, topology enters the structural floorplan path. No skeleton is
planned before placement, and most MUX nodes remain eligible for pin-driven
refinement. The resulting tree has irregular level spacing and unseeded Maze
routing.

The issue is that MUX topology is used as a validity constraint but not as an
initial geometry generator.

MUX refinement must treat recognized subtrees as movable structural units.
A subtree may translate or use an alternate legal branch side, but root
convergence, selector pins, data-pin ordering, and shared selector organization
remain valid.

### Register Bank and Ripple Carry

Adaptive spacing changes boundary pitches before rigid structure normalization.
Register Bank then fails `uniform_pitch`; Ripple Carry fails
`equal_slice_geometry`. Fixed minimum spacing succeeds because the group keeps a
uniform internal pitch.

The issue is nonuniform spacing inside a rigid repeated or carry structure, not
an inherently excessive total channel demand.

### Counter/FSM, Bitops, Wide ALU

These cases prove different rules are responsible for different behavior:

- Counter/FSM benefits from local structure materialization but currently uses
  unseeded Maze routing and has unavailable local post-processing.
- Bitops has shared groups and branch geometry, but many crossings and a local
  post-processing precondition failure.
- Wide ALU uses adaptive spacing and channel routing successfully; local/2D
  post-processing improves length and crossings. These successful aspects must
  be preserved.

## TopologyPattern Interface

Add one observation/generation representation:

```python
@dataclass(frozen=True)
class TopologyPattern:
    id: str
    kind: str
    nodes: tuple[int, ...]
    internal_nets: tuple[int, ...]
    boundary_nets: tuple[int, ...]
    boundary_ports: tuple[tuple[int, str, int, int], ...]
    relations: tuple[...]
    hard_constraints: tuple[str, ...]
    preferences: tuple[str, ...]
    anchor_nodes: tuple[int, ...]
    candidate_rules: tuple[str, ...]
    ownership_priority: int
    confidence: float
    source: str
```

Pattern kinds:

- `chain`
- `fork`
- `join`
- `fork_join`
- `spine`
- `bundle`
- `loop`
- `repeat`
- `attach`

Extraction reuses `Recognition`, `NetworkTopology`, `Net`, structure hints,
instance paths, and logical bus groups. It does not duplicate graph recognition.

## Ownership and Composition

- Each component has one primary pattern owner.
- Patterns may overlap only when one is an explicit child of another.
- Ownership priority: Loop/Repeat/Carry/Register/MUX > Fork-join > Fork/Join >
  Chain > Attach > flexible region.
- Boundary networks may be shared by multiple patterns; internal-network
  ownership is unique.
- Conflicts are resolved by priority, then confidence, then smaller node count,
  then stable ID.
- Placement generators receive only owned nodes. Boundary nodes are fixed
  anchors and are not moved by the child.

## Candidate Geometry

Candidates are generated from verified footprints, actual pins, and local
topology. They are not coordinate templates keyed by circuit name.

Candidate evaluation includes real 8x8 input/output component occupancy and
boundary grouping. A compact internal grid that violates topology port rules is
rejected; it is not accepted merely because its internal area is smaller.

### Chain

- horizontal pin-aligned sequence
- vertical/compact folded sequence
- reverse anchor growth from the strongest endpoint

### Fork

- one-sided compact branch tree
- two-sided compact branch tree
- balanced multi-column consumer grid
- short local spine where consumers are structurally ordered
- long spine only when cross-region organization demonstrably benefits

### Join

- symmetric convergence
- pin-aligned asymmetric convergence
- reverse growth from the join root
- MUX-level balanced placement using recognized levels and branch hints

### Repeat

- representative slice completion followed by rigid copies
- alternate legal row/column orientation
- preserved uniform pitch and bit order

### Loop

- state/register anchor with update cone grown around it
- feedback return path outside the core loop

### Attach

- service target anchor
- adjacent free-space candidates on all legal sides

### Fork-join

- parallel branch rows with shared entry/exit edges
- vertical branch columns
- asymmetric branch alignment by real endpoints

### Spine/Bundle

- local consumer branch tree
- short shared spine
- architectural backbone only for shared/cross-region organization
- parallel bundle lanes with ordered consumers

## Skeleton Policy

Skeleton selection considers:

- consumer regions
- component sizes and orientations
- expected trunk and branch lengths
- actual downstream direction
- area cost
- access conflicts and crossings
- whether a shared network geometrically organizes multiple functions

High fanout alone does not imply a long backbone. A local fanout first generates
compact branch candidates.

## Adaptive Spacing Integration

Spacing remains local and starts at physical minimums. For rigid patterns:

- internal repeat/carry/register boundaries preserve equal pitch;
- only the external pattern boundary is adaptive;
- expansion must not invalidate hard constraints;
- failed expansion is rolled back before accepting a candidate.

Pattern candidates use the same `SpacingPlan`, routing transactions, DRC/LVS,
and final read-back.

### Structure-Aware Geometry Variables

SpacingPlan must not treat every adjacent boundary as an independent variable
when the structure couples those boundaries.

Runtime geometry variables have explicit scopes:

- `independent`: one flexible component or one external structure boundary
- `shared_pitch`: every interval in a register bank or reproduced slice group
- `replicated_geometry`: one representative slice's internal offsets copied to
  all bit slices
- `rigid_group`: relative component geometry that cannot change internally
- `elastic_boundary`: expansion allowed only outside a rigid structure

Pattern ownership declares these variables and their domains. SpacingPlan
changes a shared variable once, applies the resulting geometry to all owned
members, and then checks the existing invariant. It must not expand each
boundary independently and only later discover that `uniform_pitch` or
`equal_slice_geometry` failed.

`SpacingPlan.expand` and `SpacingPlan.contract` therefore update every boundary
with the same runtime `scope_id` atomically. Independent boundaries remain
untouched. A failed route can request expansion through one incident boundary,
but the resulting pitch change applies to the complete shared scope before the
candidate is retried.

Hard structural relations remain mandatory. A relation is relaxed only if it is
proven to be a soft preference and the pattern provides an explicit alternative
structural variant.

Ordinary combinational regions use independent variables. Register banks use a
shared pitch plus elastic external boundaries. Carry/repeated groups use
replicated geometry and, where legal, elastic inter-slice spacing. MUX trees
move recognized subtrees. Bundles share lane direction and organization.
Unrelated patterns never share a variable.

The spacing trace records variable scope, `scope_id`, owners, before/after
values, reason, affected boundaries, and invariant results.

## Initial Layout Integration

For an eligible pattern:

1. Extract patterns and ownership.
2. Generate geometry candidates from true pins and local topology.
3. Route each candidate transactionally.
4. Reject failed candidates without changing the board.
5. Rank by existing objective plus area, directness, and shared-line evidence.
6. Continue through the existing final routing and validation pipeline.

Pattern generation must occur before global pin refinement and before
post-processing.

The topology trace records:

- extracted patterns
- candidate name and geometry source
- trial metrics
- rejection reason
- selected candidate and owning pattern

## Batches

### Batch 1: Chain, Fork, Join

Cases: simple combination, Fanout, MUX8.

Acceptance:

- Fanout no longer defaults to a single vertical column.
- Fork candidates include compact branch geometry.
- MUX tree levels are generated from recognized MUX relations.
- At least one MUX candidate avoids unseeded routing if physically possible.
- Fanout area/dead space improve without an unacceptable line-length increase.

### Batch 2: Repeat, Attach, Loop

Cases: Register Bank, Ripple Carry, Counter/FSM.

Acceptance:

- Rigid repeat/carry/register pitches survive adaptive spacing.
- Register Bank and Ripple Carry regain independent adaptive topology completion
  or report a precise physical rejection.
- Counter/FSM does not regress materially.

### Batch 3: Fork-join, Spine, Bundle

Cases: Bitops, Wide ALU.

Acceptance:

- Shared inputs and parallel networks generate ordered candidates.
- Local fanout does not default to long skeletal trunks.
- Wide ALU adaptive spacing and shared bus structure are preserved.
- Bitops crossing count is reduced or a verified tradeoff is documented.

## Testing

Per batch:

- unit tests for pattern applicability and ownership
- candidate-coordinate tests from real pins/footprints
- transaction rollback tests
- selected-candidate trace tests
- stage-1 observatory before/after comparison
- unseen structurally similar samples
- DRC, v16 read-back LVS, and finite-cycle simulation where applicable

No test may pass only because a pattern object exists. Tests must show pattern
ownership changes generated coordinates or candidate selection.

## Boundaries

- Do not increase RV32I flat search budget.
- Do not implement complete recursive physical Macro layout.
- Do not key behavior on circuit names, IDs, or fixed coordinates.
- Do not relax pin, collision, connection, DRC, LVS, or read-back rules.
