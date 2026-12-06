"""Read-only execution eligibility and progress from an active runtime view."""

from dataclasses import dataclass

from .portable import Task
from .runtime import DependencyAcceptance, TaskState, View, required_gates


@dataclass(frozen=True)
class Eligibility:
    task_id: str
    state: TaskState
    authored_readiness: str | None
    approved: bool
    required: bool
    eligible: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Counts:
    completed: int
    total: int


@dataclass(frozen=True)
class MilestoneProgress:
    milestone_id: str
    authored_decomposition: str | None
    decomposition: Counts
    required_execution: Counts
    optional_execution: Counts
    passed: bool
    reasons: tuple[str, ...]


def task_eligibility(
    view: View, task: Task, accepted: dict[str, DependencyAcceptance] | None = None,
) -> Eligibility:
    if accepted is None:
        accepted = view.accepted_dependencies()
    current = view.tasks[task.id]
    reasons = []
    if current.state not in ("PLANNED", "READY", "RETRY_PENDING", "STALE"):
        reasons.append(f"state:{current.state}")
        if current.reason is not None:
            reasons.append(f"{current.reason.kind}:{current.reason.detail}")
        for gate in task.gates:
            evidence = current.gates.get(gate.id)
            if gate.required and evidence is not None and evidence.outcome != "PASS":
                reasons.append(f"gate:{gate.id}:{evidence.outcome}")
    if current.approval is None:
        reasons.append("approval_required")
    if view.verification is not None:
        reasons.append("verification_reconciliation_required")
    if not required_gates(task):
        reasons.append("required_gate_missing")
    if current.state in ("RUNNING", "VERIFYING", "REVIEW_REQUIRED") and not view.matches_dependencies(task, accepted):
        reasons.append("dependency_binding_stale")
    reasons.extend(f"dependency:{dep}" for dep in sorted(view.missing_dependencies(task, accepted)))
    return Eligibility(
        task.id, current.state, task.readiness, current.approval is not None,
        task.required, not reasons, tuple(reasons),
    )


def readiness(view: View) -> tuple[Eligibility, ...]:
    tasks = {task.id: task for task in view.plan.tasks}
    accepted = view.accepted_dependencies()
    return tuple(task_eligibility(view, tasks[task_id], accepted) for task_id in view.plan.dependency_order())


def next_task(view: View) -> str | None:
    return next((task.task_id for task in readiness(view) if task.eligible), None)


def progress(view: View) -> tuple[MilestoneProgress, ...]:
    output = []
    current = view.accepted_dependencies()
    for milestone in sorted(view.plan.milestones, key=lambda item: item.id):
        tasks = [task for task in view.plan.tasks if task.milestone == milestone.id]
        required = [task for task in tasks if task.required]
        optional = [task for task in tasks if not task.required]
        accepted = Counts(sum(task.id in current for task in required), len(required))
        record = view.milestone(milestone.id)
        reasons = []
        if record.blocker is not None:
            reasons.append(f"{record.blocker.kind}:{record.blocker.detail}")
        if not tasks:
            reasons.append("empty_milestone")
        if accepted.completed != accepted.total:
            reasons.append("required_tasks_pending")
        if record.evidence is None:
            reasons.append("milestone_gate_required")
        elif record.evidence.outcome != "PASS":
            reasons.append(f"milestone_gate:{record.evidence.outcome}")
        if record.acceptance is None:
            reasons.append("independent_acceptance_required")
        if record.evidence is not None and record.dependencies != view.milestone_dependencies(milestone.id):
            reasons.append("milestone_task_binding_stale")
        output.append(MilestoneProgress(
            milestone.id, milestone.decomposition,
            Counts(sum(view.tasks[task.id].approval is not None for task in tasks), len(tasks)),
            accepted,
            Counts(sum(task.id in current for task in optional), len(optional)),
            not reasons, tuple(reasons),
        ))
    return tuple(output)
