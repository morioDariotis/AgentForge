"""Serial AF05 controller over the existing Scheduler and AF02 verifier."""

import hashlib
import json
import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

from .acceptance import GateApproval
from .agent_profiles import Chain, ProfileEntry, Profiles
from .agents import CapabilityApproval, CapabilityGrant
from .development_package import FileCheck
from .development_session import (
    LOCAL_RELAY,
    InfrastructureRetry,
    ProviderRetries,
    ProviderRetry,
    invocation,
    preparation_inputs,
    source_snapshot,
)
from .diagnostics import read_record
from .docker_backend import RUN_ID, DockerBackend
from .gate_engine import EvidenceStore, redact
from .gate_spec import (
    CommandGate,
    ExecutionPolicy,
    FileGate,
    GateError,
    TrustedModel,
    fingerprint,
)
from .inference import InferenceReport
from .local_approval import Digest, GitSha, RunId
from .native_worker import CORRECTIONS
from .repository import _directory, _entry
from .runtime import RuntimeStore, gate_digest
from .scheduler import Schedule, Scheduler, _lock
from .session_budget import Budget, BudgetExhausted
from .worktree import Worktrees

PROTECTED = ("verification", "af-package", "tests")
RETRY = {"implementation_failure", "candidate_failure"}


def _failure_progress(record):
    if record.classification == "candidate_failure":
        return "Verification FAIL · retained failed candidate"
    if record.classification == "implementation_failure":
        if record.result and getattr(record.result, "resource_failure", None):
            return f"Model resource limit · {record.result.resource_failure} · no candidate exported"
        rule = record.result.protocol_failure if record.result else None
        if rule in CORRECTIONS:
            return f"Model protocol FAIL · {rule} · no candidate exported"
        return "Implementation FAIL · no independent verification"
    return None


class AttemptGrant(TrustedModel):
    session: Digest
    run: RunId
    request: Digest
    launch: Digest
    approval: Digest
    snapshot: GitSha


def trusted_gates(checks, preview):
    gates, commands = [], []
    for item in checks:
        common = {"id": item.id, "required": True, "declaration_digest": gate_digest(item.declaration()),
                  "timeout": preview.gate_seconds, "max_output": preview.output_bytes}
        if isinstance(item, FileCheck):
            gate = FileGate(**common, path=item.path, predicate="sha256", max_bytes=131_072,
                            sha256=hashlib.sha256(item.text.encode()).hexdigest())
        else:
            command = invocation(item, preview.settings.verifier, preview.settings.docker.digest)
            commands.append(command)
            gate = CommandGate(**common, invocation=command)
        gates.append(gate)
    return tuple(gates), ExecutionPolicy(commands=tuple(commands), max_timeout=preview.gate_seconds,
                                         max_output=preview.output_bytes)


def _schedule(authorization, package, baseline):
    preview = authorization.preview
    scoped, gates, documents = {}, {}, {}
    names = tuple(f"cloud-{worker.cloud_role}" if worker.cloud_role else f"local-{index}"
                  for index, worker in enumerate(preview.workers, 1))
    for row in preview.source_limits:
        definitions, policy = trusted_gates(package.inventory.tasks[row.task].gates, preview)
        gates[row.task] = GateApproval(
            project_id=preview.id, subject="task", identifier=row.task, revision=package.plan.revision,
            baseline_sha=baseline, scope=row.writes, protected=PROTECTED, gates=definitions, policy=policy,
            decision=authorization.derive("gates", row.task),
        )
        grants = (
            *(CapabilityGrant(capability="repository_read", scope=path) for path in row.reads),
            *(CapabilityGrant(capability="repository_write", scope=path) for path in row.writes),
            CapabilityGrant(capability="shell_network", scope=LOCAL_RELAY),
        )
        decision = authorization.derive("capabilities", row.task)
        profiles = {name: ProfileEntry(
            provider=preview.executor, model=worker.profile_model, max_attempts=worker.attempts,
            timeout_seconds=preview.attempt_seconds, output_bytes=preview.output_bytes, context_bytes=preview.context_bytes,
            requested=grants, approvals=tuple(CapabilityApproval(grant=grant, decision_ref=decision.reference)
                                              for grant in grants),
        ) for name, worker in zip(names, preview.workers, strict=True)}
        scoped[row.task] = Profiles(profiles=profiles, chains={"session": Chain(profiles=names)})
        task = next(item for item in package.plan.tasks if item.id == row.task)
        documents[row.task] = {f"af-package/{path}": hashlib.sha256(package.files[path]).hexdigest()
                               for path in ("ARCHITECTURE.md", "ACCEPTANCE.md", task.spec)}
    return Schedule(profiles=scoped[package.order[0]], task_profiles=scoped, chain="session", gates=gates,
                    coding_image=preview.coding_image, reviewed_context=documents)


def _write_tree(root, contents):
    for name, data in contents.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as file:
            file.write(data)


def _stage(manager, root, paths):
    names = b"".join(name.encode("utf-8") + b"\x00" for name in paths)
    if names:
        manager._git(root, "add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul", input_data=names)


def _prepare(files, authorization, package, progress, snapshot, inference=None):
    root = files.root / "repo"
    trees = files.root / "trees"
    if progress.preparation is None:
        if root.exists():
            raise GateError("Preparation interrupted before its immutable baseline was recorded")
        for folder in (root, trees, files.root / "evidence", files.root / "coding", files.root / "verify"):
            folder.mkdir(mode=0o700)
        with (files.root / "evidence.key").open("xb") as file:
            file.write(os.urandom(32))
        manager = Worktrees(trees)
        manager._git(root, "init", "-b", "preparation", "--template=")
        manager._git(root, "config", "--local", "core.autocrlf", "false")
        _write_tree(root, snapshot.files)
        _stage(manager, root, snapshot.files)
        if manager._git(root, "write-tree").stdout.decode().strip() != snapshot.tree:
            raise GateError("Staging source bytes or Git modes differ from the approved original tree")
        manager._git(root, "commit", "--allow-empty", "-m", "Materialize exact AF05 source tree")
        staged_source = manager._git(root, "rev-parse", "HEAD").stdout.decode().strip()
        inputs = preparation_inputs(package)
        _write_tree(root, inputs)
        _stage(manager, root, inputs)
        manager._git(root, "commit", "-m", "Add reviewed AF05 verification and context inputs")
        baseline = manager._git(root, "rev-parse", "HEAD").stdout.decode().strip()
        progress = progress.model_copy(update={"preparation": baseline, "staged_source": staged_source})
        files.save("progress.json", progress)
    manager = Worktrees(trees, prepare=False)
    if manager._git(root, "rev-parse", progress.staged_source + "^{tree}").stdout.decode().strip() != snapshot.tree:
        raise GateError("Staged source snapshot no longer matches the original tree")
    manager._require_ancestor(root, progress.staged_source, progress.preparation)
    if tuple(sorted(path for item in manager._committed(root, progress.staged_source, progress.preparation)
                    for path in item.paths())) != tuple(sorted(preparation_inputs(package))):
        raise GateError("Preparation commit changed outside the reviewed fixture inventory")
    for name, data in preparation_inputs(package).items():
        if manager._git(root, "cat-file", "blob", f"{progress.preparation}:{name}").stdout != data:
            raise GateError("Prepared verification or context bytes differ from the imported package")
    runtime = RuntimeStore(files.root / "runtime.sqlite")
    if _entry(runtime.path, directory=False, missing=True) is None:
        runtime.initialize(authorization.preview.id, root, progress.preparation, package.plan)
    view = runtime.view()
    if (view.project_id, Path(view.repository), view.plan, view.baseline_sha) != (
        authorization.preview.id, root, package.plan, progress.preparation,
    ):
        raise GateError("Session runtime plan or preparation baseline differs")
    key = files.root / "evidence.key"
    if _entry(key, directory=False).st_size != 32 or key.lstat().st_nlink != 1:
        raise GateError("Invalid trusted verifier key")
    executable = Path(authorization.preview.settings.docker.path)
    coding = DockerBackend(executable, _directory(files.root / "coding"))
    if inference is not None:
        coding.inference = inference
    scheduler = Scheduler(runtime, manager, EvidenceStore(files.root / "evidence", key.read_bytes()),
                          _schedule(authorization, package, progress.preparation),
                          coding,
                          DockerBackend(executable, _directory(files.root / "verify")))
    scheduler._root(view)
    return scheduler, progress


def _grant(authorization, run):
    if run.stage != "prepared" or run.request is None or run.approval is None:
        raise GateError("The scheduler did not prepare a complete local Docker attempt")
    preview = authorization.preview
    boundary = next(row for row in preview.source_limits if row.task == run.task)
    expected_version = preview.native_image.version if preview.native_image else preview.settings.coding.opencode
    expected_digest = preview.native_image.digest if preview.native_image else preview.settings.coding.binary_digest
    if ((run.approval.identity, run.request.profile.model) not in {
            (row.identity, row.profile_model) for row in preview.workers}
            or run.request.profile.provider != preview.executor or run.approval.executor != preview.executor
            or run.approval.image != preview.coding_image
            or (run.approval.native_version or run.approval.opencode_version) != expected_version
            or run.approval.toolchain_digest != expected_digest
            or run.request.scope != boundary.writes):
        raise GateError("Prepared model identity, image, toolchain or scope changed")
    return AttemptGrant(session=fingerprint(authorization), run=run.id, request=fingerprint(run.request),
                        launch=fingerprint(run.approval), approval=run.approval.gate_approval_digest,
                        snapshot=run.request.candidate.sha)


def _authenticate(files, scheduler, authorization, identifier, journal):
    view = scheduler.runtime.view()
    state = view.tasks[identifier]
    accepted = state.acceptance
    if (not view.is_accepted(identifier) or accepted is None
            or accepted.decision.source != "machine-verification"
            or accepted.decision.parent_authorization != fingerprint(authorization)):
        raise GateError("Intermediate task lacks session-bound machine verification")
    event = next(((kind, data) for seq, kind, data in scheduler.runtime.events() if seq == accepted.event_version),
                 None)
    if (event is None or event[0] != "accept" or identifier not in event[1].tasks
            or event[1].tasks[identifier].acceptance != accepted or accepted.evidence != state.gates):
        raise GateError("The exact acceptance event or gate inventory changed")
    record = next((row for row in scheduler._history(journal, identifier, view.plan.revision)
                   if row.candidate == accepted.candidate and row.request
                   and row.request.attempt_version == accepted.execution.start_version), None)
    if not record or record.classification != "verification_passed":
        raise GateError("Processed attempt differs from the accepted runtime")
    _check_saved_grant(files, authorization, record)
    historical = replace(view, version=accepted.event_version - 1, tasks={
        **view.tasks, identifier: state.model_copy(update={"state": "REVIEW_REQUIRED"}),
    })
    ticket = scheduler._service(record.request.owned).prepare_review_at(historical, scheduler._approval(view, identifier))
    if ticket.digest != accepted.review_digest or accepted.decision != authorization.derive(
        "verified", ticket.digest, machine=True,
    ):
        raise GateError("Intermediate review ticket or decision differs from the authenticated candidate")
    return record


def _check_saved_grant(files, authorization, run):
    grant = _grant(authorization, run.model_copy(update={"stage": "prepared"}))
    if files.read(f"a-{run.id}.json", AttemptGrant) != grant:
        raise GateError("Stored execution approval differs from the actual attempt")
    return grant


def _failure(scheduler, record, cancel):
    if record.stage != "stopped" or record.classification == "uncertain":
        return "INTERRUPTED", "Process ownership or termination requires reconciliation"
    if cancel.is_set() or record.classification == "cancelled":
        return "CANCELLED", "Cancellation requested"
    diagnostic = scheduler.diagnostics(record.id)
    description = diagnostic.get("category") if diagnostic.get("provider_diagnostics") == "available" else None
    category = description or record.classification
    return "BLOCKED", f"Attempt stopped ({category})"


def _infrastructure_retry(files, authorization, scheduler, prior, *, manual=False):
    policy = authorization.preview.infrastructure
    if (policy == "stop" and not manual or prior.classification != "infrastructure"
            or prior.request is None or prior.approval is None or prior.receipts
            or prior.candidate != prior.request.candidate or prior.paths):
        return None
    grant = _check_saved_grant(files, authorization, prior)
    view = scheduler.runtime.view()
    state = view.tasks[prior.task]
    if (view.verification is not None or state.candidate is not None or state.gates or state.attempt is None
            or state.attempt.id != prior.id or state.execution is None
            or state.execution.start_version != prior.request.attempt_version
            or not view.matches_dependencies(view.task(prior.task))):
        return None
    owner = prior.approval.run_id
    control = scheduler.coding.state
    try:
        workspace = read_record(control / owner / "workspace.json")
        writer, probe, exporter = (workspace.get(role) for role in ("writer", "probe", "exporter"))
        if (workspace.get("run_id") != owner or workspace.get("state") != "WORKSPACE_FAILED"
                or workspace.get("resources_removed") is not True or workspace.get("workspace_probe") is not True
                or "evidence" in workspace or any(not isinstance(item, str) or not RUN_ID.fullmatch(item)
                                                   for item in (writer, probe, exporter))
                or len({owner, writer, probe, exporter}) != 4
                or _entry(control / exporter, directory=True, missing=True) is not None):
            return None
        lifecycle = read_record(control / writer / "lifecycle.json")
        checked = read_record(control / probe / "lifecycle.json")
        execution = read_record(control / writer / "execution.json")
    except FileNotFoundError:
        return None
    if (lifecycle.get("run_id") != writer or lifecycle.get("state") != "REMOVED"
            or lifecycle.get("image") != prior.approval.image or lifecycle.get("transport_uncertain") is not False
            or checked.get("run_id") != probe or checked.get("state") != "REMOVED"
            or checked.get("image") != prior.approval.image or checked.get("transport_uncertain") is not False
            or execution.get("upstream_state") != "SETTLED"
            or execution.get("transport_state") != "COMPLETED" or execution.get("cleanup") != "removed"
            or execution.get("cleanup_failure") is not None):
        return None
    consumed = control / (owner + ".consumed")
    used = _entry(consumed, directory=False)
    marker = scheduler.worktrees.directory / (Path(prior.request.owned.root).name + ".docker-writer")
    if (_entry(marker, directory=False, missing=True) is not None or used.st_nlink != 1 or used.st_size > 128
            or consumed.read_text(encoding="ascii").strip() != grant.launch):
        return None
    material = json.dumps([workspace, lifecycle, checked, execution], sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode()
    binding = {"session": grant.session, "failed_run": prior.id, "launch": grant.launch,
               "lifecycle": hashlib.sha256(material).hexdigest()}
    fault = execution.get("provider_connection_fault")
    if policy in ("retry-provider", "retry-provider-and-pipe") and fault in (
        "host-relay-refused", "local-bridge-unavailable",
    ) and type(execution.get("frontend_exit")) is int:
        approved = ProviderRetry(**binding, task=prior.task, fault=fault)
        entries = files.provider_retries().entries
        reservation = next((entry for entry in entries if entry.task == prior.task), None)
        if reservation is None and len(entries) >= 2:
            return None
    elif ((policy in ("retry-settled-once", "retry-provider-and-pipe") and execution.get("status") == "ERROR"
           and execution.get("frontend_exit") == 0 and execution.get("retryable_close") is True)
          or (manual and execution.get("status") in ("ERROR", "EXITED")
              and type(execution.get("frontend_exit")) is int
              and isinstance(execution.get("inference"), dict)
              and type(execution.get("upstream_finished")) is int
              and execution["upstream_finished"] == execution["inference"].get("forwarded")
              and isinstance(execution.get("pipe_cleanup"), dict)
              and all(execution["pipe_cleanup"].get(name) in ("closed", "closed_with_error")
                      for name in ("stdin", "stdout", "stderr")))):
        approved = InfrastructureRetry(**binding)
        saved = files.root / "infra-retry.json"
        reservation = (files.read(saved.name, InfrastructureRetry)
                       if _entry(saved, directory=False, missing=True) is not None else None)
    else:
        return None
    if reservation is not None and reservation.failed_run != prior.id:
        return None
    if reservation is not None and reservation != approved:
        raise GateError("Reserved infrastructure retry no longer matches the original execution evidence")
    return approved


def _attempts(files, authorization, scheduler, task, frontier, active, budget, emit, manual_retry=None):
    root = Path(scheduler.runtime.view().repository)
    journal = root / ".git" / "agentforge-scheduler"
    cancel = budget.cancel
    while True:
        if cancel.is_set():
            return None, "CANCELLED", "Cancellation requested"
        if datetime.now(UTC) >= authorization.deadline:
            return None, "BUDGET_EXHAUSTED", "Session deadline reached"
        prior = active if active and active.task == task else None
        if active and active.stage not in ("stopped", "prepared"):
            return None, "INTERRUPTED", "An unsettled attempt requires ownership reconciliation"
        if prior and prior.classification == "verification_passed":
            return prior, None, None
        infra = None
        if prior and prior.stage == "stopped" and prior.classification not in RETRY:
            infra = _infrastructure_retry(files, authorization, scheduler, prior,
                                          manual=manual_retry == fingerprint(prior))
            if infra is None:
                outcome, reason = _failure(scheduler, prior, cancel)
                return None, outcome, reason
        view = scheduler.runtime.view()
        history = scheduler._history(journal, task, view.plan.revision) if journal.is_dir() else ()
        selected = scheduler._profile(history, task)
        if selected is None:
            return None, "BLOCKED", "Approved implementation attempt budgets exhausted"
        repair = None
        start = None
        failed = next((row for row in reversed(history) if row.classification in RETRY), None)
        if failed and (prior is None or prior.stage != "prepared"):
            _check_saved_grant(files, authorization, failed)
            start = failed.candidate.sha
            repair = authorization.derive("repair", fingerprint(failed))
            if infra is None:
                action = "Repairing" if selected.id == failed.request.profile.id else "Escalating"
                emit(f"{action} from {start} using {selected.model}")
        allowance = authorization.preview.attempt_seconds + len(scheduler.schedule.gates[task].gates) * 30 + 60
        budget.admit(allowance)
        if prior and prior.stage == "prepared":
            window = prior
            owner = window.approval.run_id if window.approval else window.id
            if _entry(scheduler.coding.state / (owner + ".consumed"), directory=False, missing=True) is not None:
                return None, "INTERRUPTED", "Prepared attempt already has a consumed launch marker"
            if window.approval is None or window.approval.expires <= datetime.now(UTC):
                return None, "INTERRUPTED", "Prepared attempt approval has expired"
        else:
            if infra is not None:
                expected_start = start or (frontier.candidate.sha if frontier else view.baseline_sha)
                if (prior.request.profile != selected or prior.request.candidate.sha != expected_start
                        or _entry(journal / "paused", directory=False, missing=True) is not None):
                    raise GateError("Infrastructure retry would change the approved profile or snapshot, or is paused")
                if isinstance(infra, ProviderRetry):
                    entries = files.provider_retries().entries
                    if infra not in entries:
                        files.save("provider-retries.json", ProviderRetries(entries=(*entries, infra)))
                    emit(f"Provider recovery after {prior.id} ({infra.fault}) using {selected.model}")
                else:
                    files.save("infra-retry.json", infra)
                    emit(f"Infrastructure retry 1/1 after {prior.id} using {selected.model}")
                scheduler.resume(prior.id, expected_start, authorization.derive("infra-retry", fingerprint(infra)))
            scheduler.authorize_task(task, authorization.derive("task", task))
            window = scheduler.prepare("step", task=task, start=start, repair=repair)
        if window.stage != "prepared":
            return None, "BLOCKED", f"Attempt preparation stopped ({window.classification})"
        if repair and window.request.candidate != failed.candidate:
            raise GateError("Repair was not prepared from the exact failed candidate")
        if infra and (window.request.candidate != prior.request.candidate
                      or window.request.profile != prior.request.profile
                      or window.approval.identity != prior.approval.identity
                      or window.request.dependencies != prior.request.dependencies):
            raise GateError("Infrastructure retry differs from the original profile, dependencies or starting snapshot")
        if frontier and (dict(window.request.dependencies)[frontier.task].candidate != frontier.candidate
                         or (not prior and window.request.candidate != frontier.candidate)):
            raise GateError("Prepared candidate does not include the verified predecessor")
        grant = _grant(authorization, window)
        filename = f"a-{window.id}.json"
        if _entry(files.root / filename, directory=False, missing=True):
            _check_saved_grant(files, authorization, window)
        else:
            files.save(filename, grant)
        failures = sum(row.request is not None and row.request.profile.id == selected.id and row.classification in RETRY
                       for row in history)
        label = "native · " if window.approval.executor == "native" else ""
        emit(f"{label}{window.approval.identity.model} · attempt {failures + 1}/{selected.max_attempts} · {window.id}")
        budget.admit(allowance - 30)
        if window.approval.executor == "native" or authorization.preview.inference_policy:
            active = scheduler.run(window.id, digest=grant.launch, cancel=cancel,
                                   emit=lambda event: emit(event.text) if event.kind == "progress" else None)
        else:
            active = scheduler.run(window.id, digest=grant.launch, cancel=cancel)
        if budget.expired() and active.stage == "stopped":
            return None, "BUDGET_EXHAUSTED", "Session deadline reached during execution or verification"
        if message := _failure_progress(active):
            emit(message)


def _loop(files, authorization, package, scheduler, budget, emit, manual_retry=None):
    journal = Path(scheduler.runtime.view().repository) / ".git" / "agentforge-scheduler"
    frontier = None
    for index, identifier in enumerate(package.order, 1):
        view = scheduler.runtime.view()
        if view.is_accepted(identifier):
            frontier = _authenticate(files, scheduler, authorization, identifier, journal)
            continue
        active = scheduler.dry_run()["current"]
        emit(f"[{index:02}/{len(package.order):02}] {view.task(identifier).title}")
        record, outcome, reason = _attempts(files, authorization, scheduler, identifier, frontier, active, budget, emit,
                                            manual_retry)
        if record is None:
            return frontier, outcome, reason
        _check_saved_grant(files, authorization, record)
        ticket = scheduler.review(record.id)
        scheduler.review(record.id, ticket=ticket,
                         decision=authorization.derive("verified", ticket.digest, machine=True))
        frontier = _authenticate(files, scheduler, authorization, identifier, journal)
        emit(f"Verification PASS · {frontier.candidate.sha}")
    return frontier, "RUNNING", "All task gates passed. Final verification is pending."


def execute_session(files, *, cancel=None, emit=print, resume=False, inference=None, recovery=None):
    from .session_results import final_gates, publish_local, report, verify_published

    cancel = cancel if cancel is not None else Event()
    with files.lock():
        authorization, package, progress = files.reopen()
        if recovery is not None and (
                recovery.action != "retry" or recovery.session != authorization.preview.id
                or recovery.authorization != fingerprint(authorization) or recovery.progress != fingerprint(progress)
                or progress.outcome not in ("BLOCKED", "INTERRUPTED") or datetime.now(UTC) >= authorization.deadline):
            raise GateError("The retry approval, session state or deadline changed.")
        if progress.outcome in ("SUCCESS", "PARTIAL_SUCCESS"):
            if resume:
                root = Path(authorization.preview.source)
                authorization.preview.settings.check_tools()
                if _entry(files.root / "runtime.sqlite", directory=False, missing=True) is None:
                    raise GateError("Published runtime is missing")
                snapshot = source_snapshot(root, package)
                if snapshot.tree != authorization.preview.source_tree:
                    raise GateError("Published result no longer identifies the original source")
                scheduler, _ = _prepare(files, authorization, package, progress, snapshot)
                view = scheduler.runtime.view()
                journal = Path(view.repository) / ".git" / "agentforge-scheduler"
                frontier = None
                for task in package.order:
                    if not view.is_accepted(task):
                        break
                    frontier = _authenticate(files, scheduler, authorization, task, journal)
                result = verify_published(files, scheduler, progress)
                if frontier is None or result.attempted != frontier.candidate.sha:
                    raise GateError("Published result differs from the verified task frontier")
                if progress.outcome == "SUCCESS":
                    if len(progress.final_runs) != len(package.inventory.final) or progress.final_pending:
                        raise GateError("Successful session has an incomplete cumulative receipt set")
                    _, audited, _ = final_gates(files, authorization, package, scheduler, progress, frontier,
                                                Budget(authorization, files, cancel), emit)
                    if audited != "SUCCESS":
                        raise GateError("The published cumulative verification no longer passes")
            return progress
        if progress.outcome in ("CANCELLED", "BUDGET_EXHAUSTED"):
            return progress
        if progress.outcome != "AUTHORIZED" and not resume:
            return progress
        if authorization.preview.inference_policy is not None:
            if (inference is None or inference.policy != authorization.preview.inference_policy
                    or inference.ledger.id != authorization.preview.inference_ledger
                    or inference.source != (authorization.preview.source, authorization.preview.baseline)
                    or progress.outcome != "AUTHORIZED" and (not resume or recovery is None)):
                raise GateError("Metered execution requires the original live workflow ledger and its exact approval")
            if progress.outcome == "AUTHORIZED":
                inference.ledger.attach(lambda data: files.save("inference.json", InferenceReport.model_validate(data)))
            else:
                saved = files.read("inference.json", InferenceReport)
                current = InferenceReport.model_validate(inference.ledger.summary())
                if (saved.model_dump(exclude={"remaining_seconds"}) != current.model_dump(exclude={"remaining_seconds"})
                        or inference.ledger.persist is None or inference.ledger.failed or inference.ledger.denied):
                    raise GateError("Original live usage ledger is unavailable or no longer authorizes requests")
        elif inference is not None:
            raise GateError("Inference policy was not part of this session approval")
        source = Path(authorization.preview.source)
        lock_name = hashlib.sha256(os.path.normcase(str(source)).encode()).hexdigest()[:24]
        with _lock(files.base / f"source-{lock_name}.lock"):
            budget = Budget(authorization, files, cancel)
            if inference is not None:
                budget.deadline = min(budget.deadline, inference.ledger.deadline)
            scheduler = None
            try:
                with budget.active():
                    if cancel.is_set() or _entry(files.root / "cancel", directory=False, missing=True):
                        outcome, reason = "CANCELLED", "Cancellation requested before preparation"
                    else:
                        budget.admit(60)
                        progress = progress.model_copy(update={"outcome": "RUNNING", "reason": "Session running"})
                        files.save("progress.json", progress)
                        authorization.preview.settings.check_tools()
                        snapshot = source_snapshot(source, package)
                        if snapshot.tree != authorization.preview.source_tree:
                            raise GateError("Original source tree no longer matches the authorized baseline")
                        scheduler, progress = (_prepare(files, authorization, package, progress, snapshot)
                                               if inference is None else _prepare(
                                                   files, authorization, package, progress, snapshot, inference))
                        active = scheduler.dry_run()["current"]
                        if recovery is not None:
                            if (active is None or active.stage != "stopped"
                                    or fingerprint(active) != recovery.attempt
                                    or recovery.authorization != fingerprint(authorization)):
                                raise GateError("Recovery approval no longer binds the exact stopped attempt")
                            files.save(f"recovery-{active.id}.json", recovery)
                        if resume and active and active.stage not in ("prepared", "stopped"):
                            try:
                                scheduler.recover(active.id, authorization.derive("recovery", active.id))
                            except (OSError, ValueError) as exc:
                                raise InterruptedError(str(exc)) from exc
                        frontier, outcome, reason = _loop(files, authorization, package, scheduler, budget, emit,
                                                          recovery.attempt if recovery else None)
                        if inference and inference.ledger.denied and outcome not in ("INTERRUPTED", "CANCELLED"):
                            outcome, reason = "BUDGET_EXHAUSTED", "Shared inference budget cannot cover the next request"
                        if outcome == "RUNNING":
                            progress, outcome, reason = final_gates(
                                files, authorization, package, scheduler, progress, frontier, budget, emit,
                            )
                            if outcome == "SUCCESS":
                                budget.admit(30)
                                publish_local(files, authorization, package, scheduler, progress, frontier, partial=False)
                                progress = progress.model_copy(update={"result": "result.json"})
                                files.save("progress.json", progress)
                        elif frontier and outcome == "BLOCKED" and not budget.cancel.is_set():
                            current = scheduler.dry_run()["current"]
                            if (inference is not None and current is not None
                                    and _infrastructure_retry(files, authorization, scheduler, current, manual=True)):
                                reason += ". Verified predecessors retained for an explicitly approved retry."
                            else:
                                budget.admit(30)
                                publish_local(files, authorization, package, scheduler, progress, frontier, partial=True)
                                progress = progress.model_copy(update={"result": "partial.json"})
                                files.save("progress.json", progress)
                                outcome = "PARTIAL_SUCCESS"
            except BudgetExhausted as exc:
                outcome, reason = "BUDGET_EXHAUSTED", str(exc)
            except (InterruptedError, KeyboardInterrupt) as exc:
                outcome, reason = "INTERRUPTED", redact(str(exc))[:512] or "Controller interrupted"
            except (ValueError, OSError) as exc:
                outcome = "BUDGET_EXHAUSTED" if budget.expired() else "BLOCKED"
                reason = redact(str(exc))[:512]
            _, _, progress = files.reopen()
            if scheduler and outcome in ("BLOCKED", "BUDGET_EXHAUSTED", "CANCELLED"):
                current = scheduler.dry_run()["current"]
                if current and current.stage in ("running", "reconcile"):
                    outcome, reason = "INTERRUPTED", "The current attempt still requires ownership reconciliation"
            progress = progress.model_copy(update={"outcome": outcome, "reason": reason})
            files.save("progress.json", progress)
            text, data = report(files, authorization, package, progress, scheduler)
            (files.root / "report.md").write_text(text, encoding="utf-8")
            DockerBackend._store(files.root / "report.json", data)
            return progress
