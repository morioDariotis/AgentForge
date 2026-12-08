"""Publish an independently accepted local candidate to a new result branch."""

import json
import os
from dataclasses import replace

from .diagnostics import safe_text
from .gate_spec import GateError, TrustedModel, fingerprint
from .local_approval import Digest, GitSha, RunId
from .repository import _directory
from .runtime import Review


class IntegrationPreview(TrustedModel):
    run: RunId
    revision: int
    runtime_version: int
    baseline: GitSha
    candidate: GitSha
    checked_out_branch: str
    target: str
    target_sha: GitSha | None
    paths: tuple[str, ...]
    acceptance_tickets: tuple[Digest, ...]


def _preview(service, journal, run):
    view = service.runtime.view()
    current = service._read(journal / "current.json")
    if view.verification is not None or current is None or current.stage != "stopped" or any(
        item.state in ("RUNNING", "VERIFYING", "REVIEW_REQUIRED") for item in view.tasks.values()
    ):
        raise GateError("Settle all active execution and verification before integrating.")
    root = service._root(view)
    chosen = service.attempt_record(run)
    accepts = view.accepted_dependencies()
    events = {seq: data for seq, kind, data in service.runtime.events() if kind == "accept"}
    records = None
    scopes, protected, tickets = set(), set(), []
    checked = set()

    def authenticate(record):
        nonlocal records
        task = view.task(record.task)
        if task.id in checked:
            return
        state = view.tasks[task.id]
        accepted = state.acceptance
        observed = accepts.get(task.id)
        if (observed is None or accepted is None or record.stage != "stopped"
                or record.classification != "verification_passed" or record.request is None
                or (record.candidate, record.request.attempt_version, dict(record.request.dependencies))
                != (accepted.candidate, accepted.execution.start_version, accepted.execution.dependencies)
                or record.policy_digest != service._binding(task.id)):
            raise GateError("The exact candidate must have current independent acceptance.")
        event = events.get(observed.event_version)
        if event is None or task.id not in event.tasks or event.tasks[task.id].acceptance != accepted:
            raise GateError("The recorded acceptance event differs from the accepted candidate.")
        milestone = next(item for item in view.plan.milestones if item.id == task.milestone)
        if milestone.acceptance or view.milestone(task.milestone).gate is not None:
            raise GateError("This milestone requires its own final accepted result. Task result branches are disabled.")
        approval = service._approval(view, task.id)
        if accepted.evidence != state.gates:
            raise GateError("The current gate evidence differs from the independent acceptance record.")
        historical = replace(view, version=observed.event_version - 1, tasks={
            **view.tasks, task.id: state.model_copy(update={"state": "REVIEW_REQUIRED"}),
        })
        ticket = service._service(record.request.owned).prepare_review_at(historical, approval)
        if ticket.digest != accepted.review_digest:
            raise GateError("Authenticated receipts do not match the recorded acceptance ticket.")
        for dependency, binding in accepted.execution.dependencies.items():
            if accepts.get(dependency) != binding:
                raise GateError("A prerequisite acceptance changed.")
            if records is None:
                records = tuple(row for path in journal.glob("*.json") if path.stem != "current"
                                and (row := service._read(path)) is not None)
            parent = next((row for row in records if row.task == dependency and row.candidate == binding.candidate
                           and row.request and row.request.attempt_version == view.tasks[dependency].execution.start_version),
                          None)
            if parent is None:
                raise GateError("The exact prerequisite attempt is unavailable.")
            authenticate(parent)
        checked.add(task.id)
        scopes.update(approval.scope)
        protected.update(approval.protected)
        tickets.append(ticket.digest)

    authenticate(chosen)
    candidate = chosen.candidate.sha
    git = service.worktrees._git
    git(root, "merge-base", "--is-ancestor", view.baseline_sha, candidate)
    changes = service.worktrees._committed(root, view.baseline_sha, candidate)
    service.worktrees._scope(changes, tuple(sorted(scopes)), tuple(sorted(protected)))
    paths = tuple(sorted({path for item in changes for path in item.paths()}))
    if not paths:
        raise GateError("The accepted candidate has no changes to integrate.")
    checked_out = git(root, "symbolic-ref", "--short", "HEAD").stdout.decode().strip()
    branch = f"af-result/{candidate}"
    existing = git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", accepted=(0, 1))
    target = existing.stdout.decode().strip() if existing.returncode == 0 else None
    if target is not None:
        raise GateError("The exact result branch already exists. Review it in Git without overwriting it.")
    return IntegrationPreview(run=run, revision=view.plan.revision, runtime_version=view.version,
                              baseline=view.baseline_sha, candidate=candidate, checked_out_branch=checked_out,
                              target=branch, target_sha=target, paths=paths, acceptance_tickets=tuple(tickets))


def preview_integration(service, run):
    with service._lease() as journal:
        return _preview(service, journal, run)


def integrate_result(service, approved: IntegrationPreview, digest: str, decision: Review):
    if digest != fingerprint(approved) or any(
        safe_text(value, 2048) != value for value in (decision.reviewer, decision.reference)
    ):
        raise GateError("Explicit integration approval must match the exact preview.")
    with service._lease() as journal:
        if _preview(service, journal, approved.run) != approved:
            raise GateError("The integration preview is stale. Review the current result again.")
        view = service.runtime.view()
        if view.version != approved.runtime_version:
            raise GateError("The project runtime changed during integration review.")
        root = service._root(view)
        records = _directory(service.evidence.directory.parent) / "integrations"
        records.mkdir(mode=0o700, exist_ok=True)
        record = _directory(records) / f"{approved.run}.json"
        with record.open("x", encoding="utf-8") as file:
            json.dump({"preview": approved.model_dump(mode="json"), "decision": decision.model_dump(mode="json"),
                       "digest": digest}, file)
            file.flush()
            os.fsync(file.fileno())
        git = service.worktrees._git
        # A zero old value creates a new local ref only. The checkout and runtime remain at baseline.
        git(root, "update-ref", "--no-deref", f"refs/heads/{approved.target}", approved.candidate, "0" * 40)
        result = git(root, "rev-parse", "--verify", f"refs/heads/{approved.target}").stdout.decode().strip()
        if result != approved.candidate:
            raise GateError("Result branch creation requires reconciliation against the recorded intent.")
        with record.with_suffix(".done").open("x", encoding="ascii") as file:
            file.write(result + "\n")
            file.flush()
            os.fsync(file.fileno())
        return result
