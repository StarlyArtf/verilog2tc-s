"""Candidate failure classification and bounded channel recovery decisions."""

from dataclasses import replace

from .tc_geometry import GeometryError
from .tc_search_budget import PhaseTimeout
from .tc_workshop import WorkshopError


class StructureFailure(RuntimeError):
    def __init__(self, failure):
        self.failure = failure
        super().__init__(f"Invalid structure geometry: {failure}")


def failure_code(error, stage):
    if isinstance(error, PhaseTimeout) or stage == "search":
        return "budget"
    if isinstance(error, WorkshopError):
        return "canvas"
    if isinstance(error, GeometryError):
        return "drc"
    message = str(error).casefold()
    if "lvs" in message or "undriven" in message:
        return "electrical"
    if isinstance(error, StructureFailure) or stage == "structure_preflight" or "mandatory" in message:
        return "structure"
    if stage == "export":
        return "readback"
    if stage in {"hierarchy", "floorplan"}:
        return "placement"
    return "routing"


def recovery_event(engine, record):
    entry = dict(record, engine=engine)
    stage = entry.setdefault("stage", "routing")
    entry.setdefault("code", failure_code(entry.get("error", ""), stage))
    entry.setdefault("action", {"export": "next_candidate", "feedback": "retain_stable",
                                "search": "end_search"}.get(stage, "next_plan"))
    return entry


def repair_pitch(plan, recognition, failure):
    """Constrain the affected row or column group without changing node order."""
    if plan is None or failure.name != "uniform_pitch":
        return None
    bank = next(item for item in recognition.structures if item.id == failure.structure_id)
    points = [plan.slots[n] for n in bank.nodes]
    for axis, key in enumerate(("equidistant_x", "equidistant_y")):
        if len({p[1-axis] for p in points}) != 1:
            continue
        coords = [p[axis] for p in points]
        steps = {b-a for a, b in zip(coords, coords[1:])}
        if len(steps) != 1 or 0 in steps:
            continue
        group = list(range(min(coords), max(coords)+1))
        groups = getattr(plan, key)
        if group not in groups:
            return replace(plan, **{key: [*groups, group]})
    return None


def channel_recovery(error, plan, recognition, can_retry):
    code = failure_code(error, "routing")
    if can_retry and isinstance(error, StructureFailure):
        repaired = repair_pitch(plan, recognition, error.failure)
        if repaired is not None:
            return code, "restore_pitch", repaired
    if can_retry and code in {"routing", "drc"}:
        return code, "expand_spacing", plan
    return code, "next_plan", plan
