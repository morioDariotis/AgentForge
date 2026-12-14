"""Reconcile stopped scheduler owners before permitting another attempt."""

import json
from pathlib import Path
from threading import Event
from uuid import uuid4

from .agents import DOCKER_EXECUTORS, AgentResult
from .docker_backend import RUN_ID
from .gate_engine import redact
from .gate_spec import GateError, fingerprint
from .repository import _directory, _entry
from .runtime import Candidate, Review


def _record(path: Path) -> dict | None:
    entry = _entry(path, directory=False, missing=True)
    if entry is None:
        return None
    if entry.st_size > 1_048_576 or entry.st_nlink != 1:
        raise GateError("Invalid resource recovery record")
    result = json.loads(path.read_bytes())
    if not isinstance(result, dict):
        raise GateError("Malformed resource recovery record")
    return result


def _coding_cleanup(scheduler, attempt, upstream_stopped: bool) -> None:
    approval = attempt.approval
    backend = scheduler.coding
    if backend is None or approval is None or not RUN_ID.fullmatch(approval.run_id):
        raise GateError("Cannot identify the owned Docker launch")
    run_id = approval.run_id
    control = _directory(backend.state)
    marker = scheduler.worktrees.directory / (Path(attempt.request.owned.root).name + ".docker-writer")
    marker_record = _record(marker)
    if marker_record is not None and marker_record != {"run_id": run_id, "approval": fingerprint(approval)}:
        raise GateError("Writer marker does not bind the exact consumed approval")
    consumed = control / (run_id + ".consumed")
    used = _entry(consumed, directory=False, missing=True)
    if used is not None and (used.st_size > 128 or used.st_nlink != 1
                             or consumed.read_text(encoding="ascii").strip() != fingerprint(approval)):
        raise GateError("Consumed approval does not identify this Docker run")
    folder = control / run_id
    workspace = None
    if _entry(folder, directory=True, missing=True) is not None:
        workspace = _record(folder / "workspace.json")
    if workspace is not None:
        if workspace.get("run_id") != run_id or used is None:
            raise GateError("Workspace evidence does not belong to this consumed approval")
        if not workspace.get("resources_removed"):
            backend.recover_workspace(run_id)
            workspace = _record(folder / "workspace.json")
        if not workspace or workspace.get("resources_removed") is not True:
            raise GateError("Docker resource ownership or termination remains unresolved")
        for role in ("probe", "writer", "exporter"):
            identifier = workspace.get(role)
            if identifier is None:
                continue
            if not isinstance(identifier, str) or not RUN_ID.fullmatch(identifier):
                raise GateError("Invalid Docker role ownership record")
            child = control / identifier
            if _entry(child, directory=True, missing=True) is None:
                continue
            lifecycle = _record(child / "lifecycle.json")
            if not lifecycle or lifecycle.get("run_id") != identifier or lifecycle.get("state") != "REMOVED":
                raise GateError("Docker role termination remains unresolved")
            if lifecycle.get("transport_uncertain") and (role != "writer" or not upstream_stopped):
                raise GateError("Upstream inference termination remains unresolved; provide independent evidence")
    if marker_record is not None:
        marker.unlink()


def _verification_cleanup(scheduler, service, attempt, pending, decision) -> None:
    if (
        pending.subject != "task" or pending.identifier != attempt.task
        or pending.candidate != scheduler.runtime.view().tasks[attempt.task].candidate
    ):
        raise GateError("Pending verification is unrelated to the exact attempt")
    backend = scheduler.verifying
    if backend is None:
        raise GateError("Pending command verifier ownership is unavailable")
    candidates = []
    for folder in _directory(backend.state).glob("*-input"):
        run_id = folder.name.removesuffix("-input")
        if not RUN_ID.fullmatch(run_id):
            continue
        binding = _record(_directory(folder) / "verification.json")
        if binding and binding.get("verification_id") == pending.id:
            if binding.get("run_id") != run_id or binding.get("candidate") != pending.candidate.sha:
                raise GateError("Pending command verifier identity changed")
            candidates.append(run_id)
    if len(candidates) > 1:
        raise GateError("Ambiguous pending verifier ownership")
    for run_id in candidates:
        folder = backend.state / run_id
        if _entry(folder, directory=True, missing=True) is None:
            continue
        lifecycle = _record(folder / "lifecycle.json")
        if lifecycle is None or lifecycle.get("run_id") != run_id or not backend.recover(run_id):
            raise GateError("Command verifier termination remains unresolved")
    service.reconcile(pending.id, decision)


def recover(scheduler, run_id: str, decision: Review, *, upstream_stopped: bool = False,
            snapshot: str | None = None):
    """Keep ambiguous launches and uncommitted exports blocked after a restart."""
    if any(redact(text) != text for text in (decision.reviewer, decision.reference)):
        raise GateError("Reconciliation metadata contains suspected credentials or control characters")
    with scheduler._lease() as journal:
        attempt = scheduler._read(journal / "current.json")
        if not attempt or attempt.id != run_id or attempt.stage == "stopped":
            raise GateError("No matching interrupted scheduler attempt")
        view = scheduler.runtime.view()
        if attempt.revision != view.plan.revision or attempt.policy_digest != scheduler._binding(attempt.task):
            raise GateError("Current plan or gate policy differs from the reconciliation binding")
        state = view.tasks[attempt.task]
        request = attempt.request
        if request is None:
            raise GateError("Preparation stopped before worktree ownership was bound; inspect the Git candidate branch")
        if attempt.stage == "preparing" and state.state == "READY" and view.version + 1 == request.attempt_version:
            approval = scheduler._approval(view, attempt.task)
            scheduler.worktrees.observe(request.owned, request.candidate, approval.scope, protected=approval.protected,
                                        prerequisites=tuple(dep.candidate.sha for _, dep in request.dependencies))
            return scheduler._update(journal, attempt, stage="stopped", classification="infrastructure",
                                     candidate=request.candidate, decision=decision)
        if (state.attempt is None or state.attempt.id != attempt.id or state.execution is None
                or state.execution.start_version != request.attempt_version
                or state.execution.dependencies != dict(request.dependencies)
                or not view.matches_dependencies(view.task(attempt.task))):
            raise GateError("Runtime ownership or dependency binding changed")
        if request.profile.provider in DOCKER_EXECUTORS and attempt.stage in ("running", "reconcile"):
            _coding_cleanup(scheduler, attempt, upstream_stopped)
        approval = scheduler._approval(view, attempt.task)
        service = scheduler._service(request.owned)
        candidate = state.candidate or request.candidate
        # A caller may acknowledge a clean, in-scope checkpoint that was never attached.
        # It is retained for review; a new attempt will still need a separate preview.
        if snapshot is not None:
            if state.candidate is not None and snapshot != state.candidate.sha:
                raise GateError("Recovery cannot substitute the attached AF02 candidate")
            candidate = Candidate(sha=snapshot, baseline_sha=candidate.baseline_sha,
                                  plan_revision=candidate.plan_revision)
        scheduler.worktrees.observe(request.owned, candidate, approval.scope, protected=approval.protected,
                                    prerequisites=tuple(dep.candidate.sha for _, dep in request.dependencies))
        if view.verification is not None:
            _verification_cleanup(scheduler, service, attempt, view.verification, decision)
            view = scheduler.runtime.view()
        if state.state == "RUNNING":
            scheduler._finish_failed(attempt, "uncertain", "Interrupted attempt reconciled; fresh approval required")
            classification = "cancelled" if (journal / (attempt.id + ".cancel")).exists() else "infrastructure"
            return scheduler._update(journal, attempt, stage="stopped", classification=classification,
                                     candidate=candidate, decision=decision)
        if state.state not in ("VERIFYING", "REVIEW_REQUIRED") or state.candidate is None:
            raise GateError("Runtime state requires independent repair")
        return scheduler._settle(
            journal, attempt.model_copy(update={"decision": decision}), approval,
            attempt.result or AgentResult(outcome="EXITED", process="completed"), reconciled=True,
        )


def reverify(scheduler, run_id: str, decision: Review, *, cancel: Event | None = None):
    if any(redact(text) != text for text in (decision.reviewer, decision.reference)):
        raise GateError("Verification authorization contains suspected credentials or control characters")
    with scheduler._lease() as journal:
        attempt = scheduler._read(journal / "current.json")
        if (not attempt or attempt.id != run_id or attempt.stage != "stopped" or attempt.request is None
                or attempt.policy_digest != scheduler._binding(attempt.task) or attempt.classification not in (
                    "verification_pending", "infrastructure", "timeout", "cancelled",
                )):
            raise GateError("No exact stopped verification is eligible to resume")
        view = scheduler.runtime.view()
        state = view.tasks[attempt.task]
        if (view.verification is not None or state.state != "VERIFYING" or state.candidate != attempt.candidate
                or state.execution is None or state.execution.start_version != attempt.request.attempt_version
                or not view.matches_dependencies(view.task(attempt.task))):
            raise GateError("Verification restart requires a reconciled exact candidate")
        approval = scheduler._approval(view, attempt.task)
        service = scheduler._service(attempt.request.owned)
        cancelled = journal / (attempt.id + ".cancel")
        if _entry(cancelled, directory=False, missing=True) is not None:
            cancelled.rename(journal / (attempt.id + "." + uuid4().hex + ".reconciled-cancel"))
        attempt = scheduler._update(journal, attempt, stage="running", decision=decision)
        cancellation = cancel if cancel is not None else Event()
        with scheduler._watch_cancel(journal, attempt.id, cancellation):
            for gate in approval.gates:
                result = state.gates.get(gate.id)
                if result and result.outcome in ("PASS", "FAIL", "REVIEW_REQUIRED"):
                    continue
                receipt = service.verify(approval, gate.id, cancel=cancellation)
                if cancellation.is_set() or scheduler.evidence.read(receipt).process_state == "UNCERTAIN":
                    break
        result = attempt.result or AgentResult(outcome="EXITED", process="completed")
        return scheduler._settle(journal, attempt, approval, result, reconciled=True)
