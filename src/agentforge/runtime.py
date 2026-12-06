"""Local SQLite state and review evidence. No processes or gates run here."""

import hashlib
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .portable import GateSpec, PlanSnapshot, PortablePlan, Task, Text

SCHEMA_VERSION = 1
Commit = Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
TaskState = Literal[
    "PLANNED", "READY", "RUNNING", "VERIFYING", "REVIEW_REQUIRED", "RETRY_PENDING",
    "BLOCKED", "CANCELLED", "INTERRUPTED", "ACCEPTED", "STALE",
]
AttemptOutcome = Literal["STARTED", "EXITED", "TIMEOUT", "CANCELLED", "INTERRUPTED", "INFRA_ERROR"]
GateOutcome = Literal["PASS", "FAIL", "ERROR", "TIMEOUT", "REVIEW_REQUIRED", "SKIPPED"]
BlockingKind = Literal["IMPLEMENTATION", "VERIFICATION", "EXTERNAL", "PERMISSION"]


class RuntimeError(ValueError):
    """The requested operation conflicts with the runtime contract."""


class Conflict(RuntimeError):
    """The caller's runtime version is stale."""


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Review(Record):
    reviewer: Text
    reference: Text


class BlockingReason(Record):
    kind: BlockingKind
    detail: Text


class Candidate(Record):
    sha: Commit
    baseline_sha: Commit
    plan_revision: Annotated[int, Field(gt=0)]


class Attempt(Record):
    id: Text
    outcome: AttemptOutcome
    exit_code: int | None = None


class GateEvidence(Record):
    gate_id: Text
    outcome: GateOutcome
    candidate: Candidate
    definition_digest: Digest
    reference: Text


class Acceptance(Record):
    candidate: Candidate
    decision: Review
    gate_definitions: dict[str, Digest]
    evidence: dict[str, GateEvidence]


class TaskRuntime(Record):
    state: TaskState = "PLANNED"
    approval: Review | None = None
    attempt: Attempt | None = None
    candidate: Candidate | None = None
    gates: dict[str, GateEvidence] = Field(default_factory=dict)
    reason: BlockingReason | None = None
    acceptance: Acceptance | None = None
    repairs: int = 0


class MilestoneRuntime(Record):
    gate: GateSpec | None = None
    gate_approval: Review | None = None
    evidence: GateEvidence | None = None
    acceptance: Acceptance | None = None


class EventData(Record):
    revision: int | None = None
    tasks: dict[str, TaskRuntime] = Field(default_factory=dict)
    milestones: dict[str, MilestoneRuntime] = Field(default_factory=dict)
    decision: Review | None = None
    proposal_id: Text | None = None
    proposal_digest: Digest | None = None


@dataclass(frozen=True)
class View:
    project_id: str
    repository: str
    version: int
    baseline_sha: str
    plan: PortablePlan
    tasks: dict[str, TaskRuntime]
    milestones: dict[str, MilestoneRuntime]

    def task(self, task_id: str) -> Task:
        for task in self.plan.tasks:
            if task.id == task_id:
                return task
        raise RuntimeError(f"Unknown task: {task_id}")

    def missing_dependencies(self, task: Task) -> list[str]:
        return [
            dep for dep in task.depends_on
            if not self.is_accepted(dep)
        ]

    def is_accepted(self, task_id: str) -> bool:
        state = self.tasks[task_id]
        binding = state.acceptance.candidate if state.acceptance is not None else None
        return bool(
            state.state == "ACCEPTED" and binding is not None
            and binding.plan_revision == self.plan.revision
            and binding.baseline_sha == self.baseline_sha
        )

    def milestone(self, milestone_id: str) -> MilestoneRuntime:
        if not any(item.id == milestone_id for item in self.plan.milestones):
            raise RuntimeError(f"Unknown milestone: {milestone_id}")
        return self.milestones.get(milestone_id, MilestoneRuntime())

    def required_tasks(self, milestone_id: str) -> list[Task]:
        return [task for task in self.plan.tasks if task.milestone == milestone_id and task.required]


def gate_digest(gate: GateSpec) -> str:
    return hashlib.sha256(gate.to_json().encode("utf-8")).hexdigest()


def _migration_one(db: sqlite3.Connection) -> None:
    tables = (
        "CREATE TABLE project (id TEXT PRIMARY KEY, repository TEXT NOT NULL)",
        "CREATE TABLE plans (revision INTEGER PRIMARY KEY, baseline_sha TEXT NOT NULL, document TEXT NOT NULL)",
        "CREATE TABLE events (seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL)",
    )
    for sql in tables:
        db.execute(sql)
    for table in ("project", "plans", "events"):
        for action in ("UPDATE", "DELETE"):
            db.execute(
                f"CREATE TRIGGER {table}_{action.lower()} BEFORE {action} ON {table} "
                f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END"
            )
    db.execute("PRAGMA user_version = 1")


class RuntimeStore:
    """One project per SQLite file. The event high-water mark is the write token."""

    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def _connection(self, mode: Literal["ro", "rw", "rwc"]):
        uri = self.path.absolute().as_uri() + f"?mode={mode}"
        db = sqlite3.connect(uri, uri=True, isolation_level=None)
        try:
            db.execute("BEGIN" if mode == "ro" else "BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _schema(db: sqlite3.Connection, *, create: bool = False) -> None:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0 and create:
            if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                raise RuntimeError("Unversioned database is not empty")
            _migration_one(db)
        elif version != SCHEMA_VERSION:
            raise RuntimeError(f"Unsupported runtime database version: {version}")

    def initialize(self, project_id: str, repository: Path, baseline_sha: str, plan: PortablePlan) -> View:
        if not project_id.strip():
            raise RuntimeError("Project identity is required")
        Candidate(sha=baseline_sha, baseline_sha=baseline_sha, plan_revision=plan.revision)
        with self._connection("rwc") as db:
            self._schema(db, create=True)
            if db.execute("SELECT 1 FROM project LIMIT 1").fetchone():
                raise RuntimeError("Runtime is already initialized")
            db.execute("INSERT INTO project VALUES (?, ?)", (project_id, str(repository.resolve(strict=True))))
            self._insert_plan(db, baseline_sha, plan)
            self._append(db, "initialized", EventData(
                revision=plan.revision, tasks={task.id: TaskRuntime() for task in plan.tasks},
            ))
            return self._replay(db)

    @staticmethod
    def _insert_plan(db: sqlite3.Connection, baseline_sha: str, plan: PortablePlan) -> None:
        doc = PlanSnapshot(plan).to_json()
        db.execute("INSERT INTO plans VALUES (?, ?, ?)", (plan.revision, baseline_sha, doc))

    @staticmethod
    def _append(db: sqlite3.Connection, kind: str, event: EventData) -> None:
        db.execute("INSERT INTO events(kind, payload) VALUES (?, ?)", (kind, event.model_dump_json()))

    @staticmethod
    def _replay(db: sqlite3.Connection) -> View:
        project = db.execute("SELECT id, repository FROM project").fetchone()
        if project is None:
            raise RuntimeError("Runtime is not initialized")
        tasks = {}
        milestones = {}
        revision = None
        version = 0
        for version, payload in db.execute("SELECT seq, payload FROM events ORDER BY seq"):
            event = EventData.model_validate_json(payload)
            if event.revision is not None:
                revision = event.revision
                tasks.clear()
                milestones.clear()
            tasks.update(event.tasks)
            milestones.update(event.milestones)
        row = db.execute("SELECT baseline_sha, document FROM plans WHERE revision = ?", (revision,)).fetchone()
        if row is None:
            raise RuntimeError("Runtime has no active plan snapshot")
        baseline_sha, document = row
        return View(*project, version, baseline_sha, PortablePlan.from_json(document), tasks, milestones)

    def view(self) -> View:
        with self._connection("ro") as db:
            self._schema(db)
            return self._replay(db)

    def events(self) -> list[tuple[int, str, EventData]]:
        with self._connection("ro") as db:
            self._schema(db)
            return [
                (seq, kind, EventData.model_validate_json(payload))
                for seq, kind, payload in db.execute("SELECT seq, kind, payload FROM events ORDER BY seq")
            ]

    @contextmanager
    def _write(self, expected: int):
        with self._connection("rw") as db:
            self._schema(db)
            view = self._replay(db)
            if type(expected) is not int or expected != view.version:
                raise Conflict(f"Expected runtime version {expected}; current version is {view.version}")
            yield db, view

    @contextmanager
    def _change(self, expected: int, task_id: str, event: str, allowed: tuple[TaskState, ...]):
        with self._write(expected) as (db, view):
            task = view.task(task_id)
            state = view.tasks[task_id]
            if state.state not in allowed:
                raise RuntimeError(f"Cannot {event} task {task_id} in {state.state}")
            yield view, task, state
            record = TaskRuntime.model_validate(state.model_dump())
            self._append(db, event, EventData(tasks={task_id: record}))

    @staticmethod
    def _check_ready(view: View, task: Task, state: TaskRuntime) -> None:
        if state.approval is None:
            raise RuntimeError("Task requires explicit approval for this revision")
        missing = view.missing_dependencies(task)
        if missing:
            raise RuntimeError(f"Prerequisites require acceptance: {', '.join(missing)}")

    def approve(self, task_id: str, approval: Review, *, expected: int) -> None:
        with self._change(expected, task_id, "approve", ("PLANNED", "STALE")) as (_, _, state):
            state.approval = approval

    def ready(self, task_id: str, *, expected: int) -> None:
        with self._change(expected, task_id, "ready", ("PLANNED", "RETRY_PENDING", "STALE")) as (view, task, state):
            self._check_ready(view, task, state)
            state.state = "READY"
            state.reason = None

    def start(self, task_id: str, attempt_id: str, *, expected: int) -> None:
        with self._change(expected, task_id, "start", ("READY",)) as (view, task, state):
            self._check_ready(view, task, state)
            state.attempt = Attempt(id=attempt_id, outcome="STARTED")
            state.candidate = None
            state.gates.clear()
            state.acceptance = None
            state.state = "RUNNING"

    def finish(
        self, task_id: str, attempt: Attempt, *, expected: int,
        candidate: Candidate | None = None, reason: BlockingReason | None = None,
    ) -> None:
        with self._change(expected, task_id, "finish", ("RUNNING",)) as (view, _, state):
            if state.attempt is None or attempt.id != state.attempt.id or attempt.outcome == "STARTED":
                raise RuntimeError("Outcome must identify the active attempt")
            if (attempt.outcome == "EXITED") != (attempt.exit_code is not None):
                raise RuntimeError("Only EXITED attempts require an exit code")
            success = attempt.outcome == "EXITED" and attempt.exit_code == 0
            if success and candidate is not None and reason is None:
                if candidate.baseline_sha != view.baseline_sha or candidate.plan_revision != view.plan.revision:
                    raise RuntimeError("Candidate does not match the active plan and baseline")
                state.state = "VERIFYING"
                state.candidate = candidate
            elif candidate is not None or reason is None:
                raise RuntimeError("Supply a candidate for verification or a reason for failure")
            elif attempt.outcome in ("CANCELLED", "INTERRUPTED"):
                state.state = attempt.outcome
            else:
                self._pause(state, reason)
            state.attempt = attempt
            state.reason = reason

    @staticmethod
    def _pause(state: TaskRuntime, reason: BlockingReason) -> None:
        state.state = "BLOCKED"
        state.reason = reason
        if reason.kind == "IMPLEMENTATION":
            state.repairs += 1
            state.state = "RETRY_PENDING"

    def pause(self, task_id: str, reason: BlockingReason, *, expected: int) -> None:
        with self._change(
            expected, task_id, "pause", ("PLANNED", "READY", "VERIFYING", "REVIEW_REQUIRED", "RETRY_PENDING"),
        ) as (_, _, state):
            self._pause(state, reason)

    def resume(self, task_id: str, decision: Review, *, expected: int) -> None:
        with self._write(expected) as (db, view):
            view.task(task_id)
            state = view.tasks[task_id]
            if state.state not in ("BLOCKED", "CANCELLED", "INTERRUPTED"):
                raise RuntimeError("Only stopped tasks can be resumed")
            state.state = "PLANNED"
            state.reason = None
            self._append(db, "resume", EventData(tasks={task_id: state}, decision=decision))

    def record_gate(self, task_id: str, evidence: GateEvidence, *, expected: int) -> None:
        with self._change(expected, task_id, "record_gate", ("VERIFYING", "REVIEW_REQUIRED")) as (_, task, state):
            definitions = {gate.id: gate_digest(gate) for gate in task.gates}
            if evidence.candidate != state.candidate or definitions.get(evidence.gate_id) != evidence.definition_digest:
                raise RuntimeError("Gate evidence does not match the candidate and gate definition")
            state.gates[evidence.gate_id] = evidence
            state.state = "VERIFYING"

    def request_review(self, task_id: str, *, expected: int) -> None:
        with self._change(expected, task_id, "request_review", ("VERIFYING",)) as (_, _, state):
            state.state = "REVIEW_REQUIRED"

    def accept(self, task_id: str, candidate: Candidate, decision: Review, *, expected: int) -> None:
        with self._change(expected, task_id, "accept", ("REVIEW_REQUIRED",)) as (view, task, state):
            self._check_ready(view, task, state)
            if candidate != state.candidate:
                raise RuntimeError("Acceptance does not match the candidate")
            for gate in task.gates:
                evidence = state.gates.get(gate.id)
                if gate.required and (evidence is None or evidence.outcome != "PASS"):
                    raise RuntimeError(f"Required gate has no passing evidence: {gate.id}")
            state.acceptance = Acceptance(
                candidate=candidate, decision=decision,
                gate_definitions={gate.id: gate_digest(gate) for gate in task.gates}, evidence=state.gates,
            )
            state.state = "ACCEPTED"

    def revise_plan(
        self, plan: PortablePlan, *, base_revision: int, baseline_sha: str,
        decision: Review, expected: int, proposal_id: str | None = None,
        proposal_digest: str | None = None,
    ) -> View:
        if (proposal_id is None) != (proposal_digest is None):
            raise RuntimeError("Proposal ID and digest must be recorded together")
        with self._write(expected) as (db, view):
            if base_revision != view.plan.revision or baseline_sha != view.baseline_sha:
                raise Conflict("Proposal base revision or baseline does not match the active snapshot")
            if plan.revision != view.plan.revision + 1:
                raise RuntimeError("New plan revision must be exactly one greater than the active revision")
            if any(state.state == "RUNNING" for state in view.tasks.values()):
                raise RuntimeError("Finish or reconcile running attempts before revising the plan")
            replacement = {}
            for task in plan.tasks:
                previous = view.tasks.get(task.id)
                stale = previous is not None and previous.state in ("ACCEPTED", "STALE")
                replacement[task.id] = TaskRuntime(
                    state="STALE" if stale else "PLANNED",
                    reason=BlockingReason(kind="VERIFICATION", detail="Plan revision changed") if stale else None,
                )
            self._insert_plan(db, baseline_sha, plan)
            self._append(db, "revise_plan", EventData(
                revision=plan.revision, tasks=replacement, decision=decision,
                proposal_id=proposal_id, proposal_digest=proposal_digest,
            ))
            return self._replay(db)

    def invalidate(self, task_id: str, decision: Review, *, expected: int) -> None:
        with self._write(expected) as (db, view):
            view.task(task_id)
            if not view.is_accepted(task_id):
                raise RuntimeError("Only current task acceptance can be invalidated")
            affected = {task_id}
            milestones = {}
            changes = {}
            definitions = {task.id: task for task in view.plan.tasks}
            for current in view.plan.dependency_order():
                task = definitions[current]
                if current in affected or affected.intersection(task.depends_on):
                    affected.add(current)
                    state = view.tasks[current]
                    if state.state == "ACCEPTED":
                        state.state = "STALE"
                        state.reason = BlockingReason(kind="VERIFICATION", detail="Acceptance evidence invalidated")
                        changes[current] = state
                    if task.milestone in view.milestones:
                        milestone = view.milestones[task.milestone]
                        milestone.evidence = None
                        milestone.acceptance = None
                        milestones[task.milestone] = milestone
            self._append(db, "invalidate", EventData(tasks=changes, milestones=milestones, decision=decision))

    def define_milestone_gate(
        self, milestone_id: str, gate: GateSpec, approval: Review, *, expected: int,
    ) -> None:
        if not gate.required:
            raise RuntimeError("A milestone gate must be required")
        # Revalidate edits made to an existing typed gate before persisting it.
        gate = GateSpec.from_json(gate.to_json())
        with self._write(expected) as (db, view):
            view.milestone(milestone_id)
            record = MilestoneRuntime(gate=gate, gate_approval=approval)
            self._append(db, "define_milestone_gate", EventData(milestones={milestone_id: record}))

    def record_milestone_gate(self, milestone_id: str, evidence: GateEvidence, *, expected: int) -> None:
        with self._write(expected) as (db, view):
            record = view.milestone(milestone_id)
            binding = evidence.candidate
            if (record.gate is None or evidence.gate_id != record.gate.id
                    or evidence.definition_digest != gate_digest(record.gate)
                    or binding.plan_revision != view.plan.revision or binding.baseline_sha != view.baseline_sha):
                raise RuntimeError("Milestone evidence does not match the approved gate and active revision")
            if not any(task.milestone == milestone_id for task in view.plan.tasks):
                raise RuntimeError("Empty milestones cannot be verified")
            if any(not view.is_accepted(task.id) for task in view.required_tasks(milestone_id)):
                raise RuntimeError("Required milestone tasks must be accepted before final verification")
            record.evidence = evidence
            record.acceptance = None
            self._append(db, "record_milestone_gate", EventData(milestones={milestone_id: record}))

    def accept_milestone(
        self, milestone_id: str, candidate: Candidate, decision: Review, *, expected: int,
    ) -> None:
        with self._write(expected) as (db, view):
            record = view.milestone(milestone_id)
            evidence = record.evidence
            if not any(task.milestone == milestone_id for task in view.plan.tasks):
                raise RuntimeError("Empty milestones cannot be accepted")
            if any(not view.is_accepted(task.id) for task in view.required_tasks(milestone_id)):
                raise RuntimeError("Required milestone tasks must be accepted")
            if evidence is None or evidence.outcome != "PASS" or evidence.candidate != candidate:
                raise RuntimeError("Milestone requires passing gate evidence for this candidate")
            record.acceptance = Acceptance(
                candidate=candidate, decision=decision,
                gate_definitions={evidence.gate_id: evidence.definition_digest},
                evidence={evidence.gate_id: evidence},
            )
            self._append(db, "accept_milestone", EventData(milestones={milestone_id: record}))
