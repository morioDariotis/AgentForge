"""Trusted gate orchestration and exact-evidence acceptance for AF01 runtime."""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Literal

from .gate_engine import Evidence, GateContext, GateEngine, Receipt, redact
from .gate_spec import (
    CommandGate,
    ExecutionPolicy,
    GateError,
    IsolatedInvocation,
    ManualGate,
    TrustedGate,
    TrustedModel,
    authorize,
    fingerprint,
    path_matches,
)
from .portable import GateSpec
from .runtime import (
    Candidate,
    Conflict,
    Digest,
    GateEvidence,
    Review,
    RuntimeStore,
    View,
    gate_digest,
)
from .worktree import OwnedWorktree, ProtectedApproval, Worktrees


class GateApproval(TrustedModel):
    project_id: str
    subject: Literal["task", "milestone"]
    identifier: str
    revision: int
    baseline_sha: str
    gates: tuple[TrustedGate, ...]
    policy: ExecutionPolicy
    scope: tuple[str, ...]
    decision: Review
    protected: tuple[str, ...] = ()
    protected_approval: ProtectedApproval | None = None


class ReviewTicket(TrustedModel):
    version: int
    digest: Digest


def _reference(receipt: Receipt) -> str:
    return f"af02:{receipt.id}:{receipt.digest}"


def _receipt(reference: str) -> Receipt:
    prefix, *parts = reference.split(":")
    if prefix != "af02" or len(parts) != 2:
        raise GateError("Runtime result is not authenticated gate evidence")
    return Receipt(id=parts[0], digest=parts[1])


class AcceptanceService:
    """Runs in the trusted orchestrator. Never hand this object or its key to agents."""

    def __init__(self, runtime: RuntimeStore, worktrees: Worktrees, owned: OwnedWorktree, engine: GateEngine):
        self.runtime = runtime
        self.worktrees = worktrees
        self.owned = owned
        self.engine = engine

    def _observe(self, approval: GateApproval, context: GateContext):
        return self.worktrees.observe(
            self.owned, context.candidate, approval.scope, protected=approval.protected,
            approval=approval.protected_approval,
            prerequisites=tuple(item.candidate.sha for item in context.dependencies.values()),
            milestone=approval.subject == "milestone",
        )

    def _session(self, view: View, approval: GateApproval, candidate: Candidate | None):
        if view.verification is not None:
            raise Conflict("Outstanding verification requires explicit reconciliation")
        if (
            Path(view.repository) != Path(self.owned.repository) or approval.project_id != view.project_id
            or approval.revision != view.plan.revision or approval.baseline_sha != view.baseline_sha
        ):
            raise GateError("Gate approval does not match the repository and active plan")
        for review in (approval.decision, approval.protected_approval.decision if approval.protected_approval else None):
            if review is not None and any(redact(text) != text for text in (review.reviewer, review.reference)):
                raise GateError("Review metadata contains suspected credentials or control characters")
        if approval.protected_approval is not None and approval.protected_approval.decision == approval.decision:
            raise GateError("Protected paths require a separate independent review record")
        name = approval.identifier
        if approval.subject == "task":
            task = view.task(name)
            state = view.tasks[name]
            if state.state not in ("VERIFYING", "REVIEW_REQUIRED") or not view.matches_dependencies(task):
                raise GateError("Task has no current verification attempt with valid prerequisites")
            if any(not any(path_matches(prefix, scope) for scope in task.scope) for prefix in approval.scope):
                raise GateError("Approved worktree scope exceeds the task scope")
            if candidate is not None and candidate != state.candidate:
                raise GateError("Requested snapshot differs from the active task candidate")
            candidate = state.candidate
            execution = state.execution
            if execution is None:
                raise GateError("Missing runtime attempt binding")
            attempt = execution.start_version
            dependencies = execution.dependencies
            declarations = {gate.id: gate for gate in task.gates}
        else:
            milestone = view.milestone(name)
            if milestone.blocker is not None:
                raise GateError("Milestone verification requires reconciliation")
            dependencies = view.milestone_dependencies(name)
            if any(task.id not in dependencies for task in view.required_tasks(name)):
                raise GateError("Milestone requires accepted tasks")
            if not any(task.milestone == name for task in view.plan.tasks):
                raise GateError("Empty milestones cannot be verified")
            if milestone.gate is None or milestone.gate_approval != approval.decision:
                raise GateError("Milestone requires a current approved gate")
            declarations = {milestone.gate.id: milestone.gate}
            attempt = None
            if candidate is None and milestone.evidence is not None:
                candidate = milestone.evidence.candidate
        if candidate is None or (candidate.plan_revision, candidate.baseline_sha) != (
            view.plan.revision, view.baseline_sha,
        ):
            raise GateError("Missing candidate for the active plan and baseline")
        gates = {gate.id: gate for gate in approval.gates}
        if set(gates) != set(declarations) or len(gates) != len(approval.gates):
            raise GateError("Approved gate definitions must match all applicable declarations")
        if not any(gate.required for gate in declarations.values()):
            raise GateError("Required gate definition is missing")
        for name, gate in gates.items():
            declaration = declarations[name]
            if (gate.kind, gate.required, gate.declaration_digest) != (
                declaration.type, declaration.required, gate_digest(declaration),
            ):
                raise GateError("Approved gate definition differs from the active declaration")
            if isinstance(gate, CommandGate) and isinstance(gate.invocation, IsolatedInvocation) and any(
                not any(path_matches(test, prefix) for prefix in approval.protected)
                for test in gate.invocation.trusted_tests
            ):
                raise GateError("Trusted command test files must be protected by the gate approval")
        composition = self.worktrees.composition(
            self.owned, candidate, tuple(item.candidate.sha for item in dependencies.values()),
            milestone=approval.subject == "milestone",
        )
        context = GateContext(
            project_id=view.project_id, task_id=approval.identifier, subject=approval.subject,
            attempt_version=attempt, candidate=candidate, dependencies=dependencies,
            verification_version=view.version, approval_digest=fingerprint(approval),
            composition_digest=composition.digest,
        )
        return context, declarations, gates

    @staticmethod
    def _gate(gates: dict, gate_id: str):
        if gate_id not in gates:
            raise GateError("Gate is outside the approved definition set")
        return gates[gate_id]

    def verify(
        self, approval: GateApproval, gate_id: str, *, candidate: Candidate | None = None,
        cancel: Event | None = None, skip_reason: str | None = None,
    ) -> Receipt:
        view = self.runtime.view()
        context, declarations, gates = self._session(view, approval, candidate)
        gate = self._gate(gates, gate_id)
        if gate.kind == "command" and skip_reason is None:
            verification_id = self.runtime.begin_verification(
                approval.subject, approval.identifier, context.candidate, gate_id, expected=view.version,
            )
            view = self.runtime.view()
            if view.version != verification_id:
                raise Conflict("Runtime changed before launch. Reconcile the outstanding verification")
            context = context.model_copy(update={
                "verification_id": verification_id, "verification_version": verification_id,
            })
        receipt = self.engine.run(context, declarations[gate_id], gate, approval.policy,
                                  lambda: self._observe(approval, context),
                                  cancel=cancel, skip_reason=skip_reason)
        self._attach(approval, view, context, declarations[gate_id], gate, receipt)
        return receipt

    def _validate(
        self, approval: GateApproval, context: GateContext, gate: TrustedGate, receipt: Receipt,
    ) -> Evidence:
        evidence = self.engine.store.read(receipt)
        if (
            evidence.context.model_copy(update={
                "verification_version": context.verification_version, "verification_id": context.verification_id,
            }) != context
            or evidence.context.verification_version is None
            or evidence.context.verification_version > context.verification_version
            or evidence.gate_id != gate.id or evidence.definition_digest != fingerprint(gate)
            or evidence.policy_digest != fingerprint(approval.policy)
        ):
            raise GateError("Verified evidence does not match the approved candidate, task or gate")
        if isinstance(gate, ManualGate) and evidence.outcome in ("PASS", "FAIL") and (
            evidence.manual_review is None or evidence.manual_parent is None
        ):
            raise GateError("Manual gate requires a trusted independent decision")
        return evidence

    def _attach(
        self, approval: GateApproval, view: View, context: GateContext, declaration: GateSpec,
        gate: TrustedGate, receipt: Receipt,
    ) -> None:
        evidence = self._validate(approval, context, gate, receipt)
        if (evidence.context.verification_version != view.version
                or evidence.context.verification_id != context.verification_id):
            raise Conflict("Gate result was produced for a stale runtime version")
        # A failed observation can still be recorded as non-PASS for diagnostics.
        if evidence.outcome in ("PASS", "REVIEW_REQUIRED"):
            observation = self._observe(approval, context)
            authorize(declaration, gate, approval.policy, observation.worktree)
        verdict = "ERROR" if evidence.outcome == "INTERRUPTED" else evidence.outcome
        result = GateEvidence(
            gate_id=gate.id, candidate=context.candidate, outcome=verdict,
            definition_digest=gate_digest(declaration), reference=_reference(receipt),
            attempt_version=context.attempt_version,
        )
        uncertain = evidence.process_state == "UNCERTAIN"
        if approval.subject == "task":
            self.runtime.record_gate(
                approval.identifier, result, expected=view.version,
                verification_id=context.verification_id, uncertain=uncertain,
            )
        else:
            self.runtime.record_milestone_gate(
                approval.identifier, result, expected=view.version, dependencies=context.dependencies,
                verification_id=context.verification_id, uncertain=uncertain,
            )

    def reconcile(self, verification_id: int, decision: Review) -> None:
        if any(redact(text) != text for text in (decision.reviewer, decision.reference)):
            raise GateError("Reconciliation metadata contains suspected credentials or control characters")
        self.runtime.reconcile_verification(verification_id, decision, expected=self.runtime.view().version)

    @staticmethod
    def _results(view: View, approval: GateApproval) -> dict[str, GateEvidence]:
        if approval.subject == "task":
            return view.tasks[approval.identifier].gates
        evidence = view.milestone(approval.identifier).evidence
        return {} if evidence is None else {evidence.gate_id: evidence}

    def decide_manual(self, approval: GateApproval, receipt: Receipt, decision: Review, *, passed: bool) -> Receipt:
        if type(passed) is not bool or any(redact(text) != text for text in (decision.reviewer, decision.reference)):
            raise GateError("Manual decision must be explicit and free of credential-shaped metadata")
        view = self.runtime.view()
        context, declarations, gates = self._session(view, approval, None)
        pending = self.engine.store.read(receipt)
        gate = self._gate(gates, pending.gate_id)
        current = self._results(view, approval).get(gate.id)
        if not isinstance(gate, ManualGate) or current is None or current.reference != _reference(receipt):
            raise GateError("Manual result requires the currently recorded pending receipt")
        self._validate(approval, context, gate, receipt)
        if pending.outcome != "REVIEW_REQUIRED":
            raise GateError("Manual gate is not pending review")
        self._observe(approval, context)
        now = datetime.now(UTC).isoformat()
        decided = pending.model_copy(update={
            "context": context, "outcome": "PASS" if passed else "FAIL", "manual_review": decision,
            "manual_parent": receipt.digest, "diagnostic_code": "manual_decision", "diagnostic": "Explicit manual decision",
            "started_at": now, "ended_at": now, "duration": 0.0,
        })
        result = self.engine.store._publish(decided, {})
        self._attach(approval, view, context, declarations[gate.id], gate, result)
        return result

    def _ticket(self, view: View, approval: GateApproval) -> tuple[ReviewTicket, GateContext]:
        context, declarations, gates = self._session(view, approval, None)
        observation = self._observe(approval, context)
        results = self._results(view, approval)
        if results.keys() - gates.keys():
            raise GateError("Runtime has results outside the approved gate set")
        references = {}
        for gate_id, gate in gates.items():
            authorize(declarations[gate_id], gate, approval.policy, observation.worktree)
            result = results.get(gate_id)
            if result is None and gate.required:
                raise GateError(f"Required gate {gate_id} has no verified PASS")
            if result is None:
                continue
            receipt = _receipt(result.reference)
            evidence = self._validate(approval, context, gate, receipt)
            if gate.required and (result.outcome != "PASS" or evidence.outcome != "PASS"):
                raise GateError(f"Required gate {gate_id} has no verified PASS")
            references[gate_id] = receipt.digest
        decision_set = {"context": context.model_dump(mode="json"), "gate_evidence": references}
        digest = hashlib.sha256(json.dumps(decision_set, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return ReviewTicket(version=view.version, digest=digest), context

    def prepare_review(self, approval: GateApproval) -> ReviewTicket:
        return self.prepare_review_at(self.runtime.view(), approval)

    def prepare_review_at(self, view: View, approval: GateApproval) -> ReviewTicket:
        ticket, _ = self._ticket(view, approval)
        if approval.subject == "task" and view.tasks[approval.identifier].state == "VERIFYING":
            self.runtime.request_review(approval.identifier, expected=view.version)
            ticket, _ = self._ticket(self.runtime.view(), approval)
        return ticket

    def accept(self, approval: GateApproval, ticket: ReviewTicket, decision: Review) -> None:
        if any(redact(text) != text for text in (decision.reviewer, decision.reference)):
            raise GateError("Review metadata contains suspected credentials or control characters")
        view = self.runtime.view()
        if view.version != ticket.version:
            raise Conflict("Review evidence or runtime version changed")
        current, context = self._ticket(view, approval)
        if current != ticket:
            raise Conflict("Review is not bound to the current evidence set")
        if approval.subject == "task":
            self.runtime.accept(
                approval.identifier, context.candidate, decision, expected=view.version,
                attempt_version=context.attempt_version, review_digest=ticket.digest,
            )
        else:
            self.runtime.accept_milestone(
                approval.identifier, context.candidate, decision, expected=view.version, review_digest=ticket.digest,
            )
