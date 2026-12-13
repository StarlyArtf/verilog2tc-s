"""Structure-scoped geometry variables applied by SpacingPlan-adjacent flow."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass


@dataclass(frozen=True)
class RigidGeometryScope:
    id: str
    scope: str
    members: tuple[int, ...]
    groups: tuple[tuple[int, ...], ...]
    relations: tuple[str, ...]

    def to_dict(self):
        return {
            "id": self.id,
            "scope": self.scope,
            "members": list(self.members),
            "groups": [list(group) for group in self.groups],
            "relations": list(self.relations),
        }


def extract_rigid_geometry_scopes(recognition):
    scopes = []
    for item in recognition.structures:
        if item.kind == "register_bank" and len(item.nodes) > 1:
            scopes.append(RigidGeometryScope(
                id=f"geometry-shared-pitch-{item.id}",
                scope="shared_pitch",
                members=tuple(item.nodes),
                groups=(tuple(item.nodes),),
                relations=("register_bank", "uniform_pitch", "preserve_order"),
            ))
        elif item.kind == "carry_chain":
            groups = tuple(tuple(group) for group in item.hints.get("slices", ()))
            if len(groups) > 1:
                scopes.append(RigidGeometryScope(
                    id=f"geometry-carry-{item.id}",
                    scope="replicated_geometry",
                    members=tuple(node for group in groups for node in group),
                    groups=groups,
                    relations=("carry_chain", "equal_slice_geometry", "carry_order"),
                ))
        elif item.kind == "repeat":
            groups = tuple(tuple(group) for group in item.hints.get("instances", ()))
            if len(groups) > 1:
                scopes.append(RigidGeometryScope(
                    id=f"geometry-repeat-{item.id}",
                    scope="replicated_geometry",
                    members=tuple(node for group in groups for node in group),
                    groups=groups,
                    relations=("repeat", "equal_instance_geometry"),
                ))
    return tuple(scopes)


def _shared_pitch_scope(positions, scope):
    members = scope.members
    xs = [positions[node][0] for node in members]
    ys = [positions[node][1] for node in members]
    axis = 0 if max(xs)-min(xs) >= max(ys)-min(ys) else 1
    # The recognized lane index supplies order. Geometry supplies direction.
    ordered = scope.members
    values = sorted(positions[node][axis] for node in ordered)
    deltas = [
        b-a for a, b in zip(values, values[1:]) if b > a
    ]
    pitch = max(8, min(deltas)) if deltas else 8
    if positions[ordered[-1]][axis] < positions[ordered[0]][axis]:
        pitch = -pitch
    secondary_axis = 1-axis
    secondary = positions[ordered[0]][secondary_axis]
    updated = dict(positions)
    before = {node: positions[node] for node in ordered}
    base = positions[ordered[0]][axis]
    for index, node in enumerate(ordered):
        if axis == 0:
            updated[node] = base + index*pitch, secondary
        else:
            updated[node] = secondary, base + index*pitch
    return updated, {
        "id": scope.id,
        "scope": "shared_pitch",
        "members": list(scope.members),
        "axis": "xy"[axis],
        "pitch": abs(pitch),
        "before": {str(node): list(point) for node, point in before.items()},
        "after": {str(node): list(updated[node]) for node in ordered},
        "changed_members": [node for node in ordered if updated[node] != before[node]],
        "relations": list(scope.relations),
    }


def _shape(positions, group):
    bx, by = positions[group[0]]
    return tuple((positions[node][0]-bx, positions[node][1]-by) for node in group)


def _replicated_scope(positions, scope):
    shapes = [_shape(positions, group) for group in scope.groups]
    master = Counter(shapes).most_common(1)[0][0]
    updated = dict(positions)
    before = {node: positions[node] for node in scope.members}
    origins = [positions[group[0]] for group in scope.groups]
    if "carry_chain" in scope.relations:
        from .tc_layout_invariants import ordered_axis

        if ordered_axis(origins) is None:
            # Repair a scrambled slice placement by permuting entire templates.
            for axis in (0, 1):
                if len({point[axis] for point in origins}) == len(origins):
                    origins.sort(key=lambda p: p[axis], reverse=origins[-1][axis] < origins[0][axis])
                    break
    for group, base in zip(scope.groups, origins, strict=True):
        for node, (dx, dy) in zip(group, master, strict=True):
            updated[node] = base[0]+dx, base[1]+dy
    return updated, {
        "id": scope.id,
        "scope": "replicated_geometry",
        "members": list(scope.members),
        "groups": [list(group) for group in scope.groups],
        "before": {str(node): list(point) for node, point in before.items()},
        "after": {str(node): list(updated[node]) for node in scope.members},
        "changed_members": [
            node for node in scope.members if updated[node] != before[node]
        ],
        "relations": list(scope.relations),
    }


def apply_structure_aware_geometry(positions, scopes):
    """Apply pattern-scoped variables and return a traceable change list."""
    updated = dict(positions)
    records = []
    ordered = sorted(
        scopes,
        key=lambda scope: (scope.scope == "shared_pitch", scope.id),
    )
    for scope in ordered:
        if not set(scope.members) <= updated.keys():
            continue
        if scope.scope == "shared_pitch":
            updated, record = _shared_pitch_scope(updated, scope)
        else:
            updated, record = _replicated_scope(updated, scope)
        records.append(record)
    return updated, records
