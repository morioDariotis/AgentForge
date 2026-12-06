"""Read-only bootstrap validation of the portable development graph."""
import json
from pathlib import Path


class PlanError(ValueError):
    pass


def load_plan(path: Path) -> dict:
    plan = json.loads(path.read_text(encoding="utf-8"))
    validate_plan(plan)
    return plan


def validate_plan(plan: dict) -> list[str]:
    if not isinstance(plan, dict) or type(plan.get("schema_version")) is not int or plan["schema_version"] != 1:
        raise PlanError("Unsupported plan schema")
    milestones = plan.get("milestones")
    tasks = plan.get("tasks")
    if not isinstance(milestones, list) or not milestones or not isinstance(tasks, list) or not tasks:
        raise PlanError("Nonempty milestones and tasks required")
    ids = set()
    for ms in milestones:
        if not isinstance(ms, dict) or not isinstance(ms.get("id"), str) or not ms["id"] or ms["id"] in ids:
            raise PlanError("Invalid or duplicate milestone")
        ids.add(ms["id"])
    by_id = {}
    for task in tasks:
        if not isinstance(task, dict):
            raise PlanError("Task must be an object")
        tid = task.get("id")
        if not isinstance(tid, str) or not tid or tid in by_id:
            raise PlanError("Invalid or duplicate task id")
        if task.get("milestone") not in ids:
            raise PlanError(f"Unknown milestone: {tid}")
        for field in ("title", "objective", "spec"):
            if not isinstance(task.get(field), str) or not task[field].strip():
                raise PlanError(f"Missing {field}: {tid}")
        for field in ("depends_on", "acceptance", "scope"):
            values = task.get(field)
            if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
                raise PlanError(f"Invalid {field}: {tid}")
            if field != "depends_on" and not values:
                raise PlanError(f"Empty {field}: {tid}")
        if len(set(task["depends_on"])) != len(task["depends_on"]):
            raise PlanError(f"Duplicate dependency: {tid}")
        by_id[tid] = task
    for tid, task in by_id.items():
        for dep in task["depends_on"]:
            if dep not in by_id:
                raise PlanError(f"Missing dependency {dep}: {tid}")
    order = []
    remaining = set(by_id)
    while remaining:
        ready = sorted(t for t in remaining if not (set(by_id[t]["depends_on"]) & remaining))
        if not ready:
            raise PlanError("Dependency cycle: " + ", ".join(sorted(remaining)))
        order.extend(ready)
        remaining.difference_update(ready)
    return order
