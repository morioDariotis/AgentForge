"""Cumulative AF02 verification and local publication for an approved session."""

import hashlib
import json
from pathlib import Path

from .development_session import InfrastructureRetry
from .gate_engine import GateContext, Receipt, redact
from .gate_spec import GateError, TrustedModel, fingerprint
from .local_approval import Digest, GitSha
from .repository import _directory, _entry

MAX_PATCH = 12 * 1024 * 1024


class PublishedResult(TrustedModel):
    branch: str
    commit: GitSha
    attempted: GitSha
    tree: GitSha
    patch: Digest
    partial: bool


def _observed(package, scheduler, frontier):
    from .session_runner import PROTECTED

    view = scheduler.runtime.view()
    accepted = view.accepted_dependencies()
    if not frontier or frontier.task not in accepted or accepted[frontier.task].candidate != frontier.candidate:
        raise GateError("No current verified development frontier")
    prefix = package.order[:package.order.index(frontier.task) + 1]
    if set(prefix) != set(accepted):
        raise GateError("The accepted task frontier differs from the authorized linear chain")
    scope = tuple(dict.fromkeys(path for task in prefix for path in view.task(task).scope))
    commits = tuple(accepted[task].candidate.sha for task in prefix)
    if len(set(commits)) != len(commits):
        raise GateError("Every task must produce an independently verified cumulative checkpoint")
    return scheduler.worktrees.observe(frontier.request.owned, frontier.candidate, scope, protected=PROTECTED,
                                       prerequisites=commits[:-1], milestone=True)


def _restore_receipt(store, context, gate_id):
    """Recover a committed signed result after interruption between receipt and cursor writes."""
    matches = []
    for index, path in enumerate(store.directory.iterdir()):
        if index >= 1024:
            raise GateError("Session receipt recovery inventory is too large")
        if len(path.name) != 32 or any(char not in "0123456789abcdef" for char in path.name):
            continue
        _directory(path)
        manifest = path / "manifest"
        info = _entry(manifest, directory=False, missing=True)
        if info is None:
            continue
        if info.st_nlink != 1 or info.st_size > 1_048_576:
            raise GateError("Session evidence recovery found an invalid manifest")
        _, separator, body = manifest.read_bytes().partition(b"\n")
        if not separator:
            raise GateError("Session evidence recovery found an invalid manifest")
        row = json.loads(body)
        if row.get("context") == context.model_dump(mode="json") and row.get("gate_id") == gate_id:
            receipt = Receipt(id=path.name, digest=hashlib.sha256(body).hexdigest())
            store.read(receipt)
            matches.append(receipt)
    if len(matches) != 1:
        raise GateError("Final verifier intent has no unique authenticated completion. Reconcile ownership first.")
    return matches[0]


def final_gates(files, authorization, package, scheduler, progress, frontier, budget, emit):
    from .session_runner import trusted_gates

    if frontier is None or frontier.task != package.order[-1]:
        raise GateError("Final regression requires all cumulative task checkpoints")
    service = scheduler._service(frontier.request.owned)
    view = scheduler.runtime.view()
    observed = _observed(package, scheduler, frontier)
    definitions, policy = trusted_gates(package.inventory.final, authorization.preview)
    recorded = {gate_id: Receipt(id=receipt, digest=digest) for gate_id, receipt, digest in progress.final_runs}
    if len(recorded) != len(progress.final_runs) or recorded.keys() - {gate.id for gate in definitions}:
        raise GateError("Final gate record inventory differs from the approved package")
    for index, (check, gate) in enumerate(zip(package.inventory.final, definitions, strict=True), 1):
        binding = hashlib.sha256((fingerprint(authorization) + fingerprint(gate) + fingerprint(policy)).encode()).hexdigest()
        context = GateContext(project_id=view.project_id, task_id="AF05-final", subject="milestone",
                              attempt_version=None, candidate=frontier.candidate,
                              dependencies=view.accepted_dependencies(), verification_version=view.version,
                              verification_id=view.version + index, approval_digest=binding,
                              composition_digest=observed.composition_digest)
        receipt = recorded.get(gate.id)
        if receipt is None:
            if budget.cancel.is_set():
                return progress, "CANCELLED", "Final verification was cancelled"
            budget.admit(gate.timeout + 40)
            if progress.final_pending:
                if progress.final_pending != gate.id:
                    raise GateError("Unexpected final verifier intent")
                try:
                    receipt = _restore_receipt(service.engine.store, context, gate.id)
                except GateError as exc:
                    return progress, "INTERRUPTED", str(exc)
            else:
                progress = progress.model_copy(update={"final_pending": gate.id})
                files.save("progress.json", progress)
                receipt = service.engine.run(context, check.declaration(), gate, policy,
                                             lambda: _observed(package, scheduler, frontier), cancel=budget.cancel)
            progress = progress.model_copy(update={
                "final_pending": None, "final_runs": (*progress.final_runs, (gate.id, receipt.id, receipt.digest)),
            })
            files.save("progress.json", progress)
        evidence = service.engine.store.read(receipt)
        if (evidence.context != context or evidence.gate_id != gate.id
                or evidence.definition_digest != fingerprint(gate) or evidence.policy_digest != fingerprint(policy)):
            raise GateError("Final receipt differs from the authorized candidate and gate definition")
        emit(f"Final gate {gate.id} · {evidence.outcome}")
        if evidence.process_state == "UNCERTAIN":
            return progress, "INTERRUPTED", f"Final gate {gate.id} requires process reconciliation"
        if evidence.outcome != "PASS":
            return progress, "CANCELLED" if budget.cancel.is_set() else "BLOCKED", (
                f"Final gate {gate.id} reported {evidence.outcome}"
            )
    return progress, "SUCCESS", "All task and cumulative regression gates passed"


def _patch(root, git, baseline, tree):
    patch = git(root, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--binary", baseline, tree, "--").stdout
    if not patch or len(patch) > MAX_PATCH:
        raise GateError("Source-to-result patch is empty or exceeds its supported byte bound")
    return patch


def _write_once(path, data):
    if _entry(path, directory=False, missing=True):
        if path.stat().st_nlink != 1 or path.stat().st_size != len(data) or path.read_bytes() != data:
            raise GateError("A published session artifact differs from its recorded bytes")
    else:
        with path.open("xb") as file:
            file.write(data)


def publish_local(files, authorization, package, scheduler, progress, frontier, *, partial):
    _observed(package, scheduler, frontier)
    view = scheduler.runtime.view()
    root = scheduler._root(view)
    git = scheduler.worktrees._git
    source_tree = git(root, "rev-parse", progress.staged_source + "^{tree}").stdout.decode().strip()
    if source_tree != authorization.preview.source_tree:
        raise GateError("Result staging source tree differs from the approved original")
    tree = git(root, "rev-parse", frontier.candidate.sha + "^{tree}").stdout.decode().strip()
    branch = f"af-result/{'partial-' if partial else ''}{authorization.preview.id}"
    ref = f"refs/heads/{branch}"
    patch = _patch(root, git, progress.staged_source, tree)
    digest = hashlib.sha256(patch).hexdigest()
    filename = "partial.json" if partial else "result.json"
    if _entry(files.root / filename, directory=False, missing=True):
        result = files.read(filename, PublishedResult)
        if (result.branch, result.attempted, result.tree, result.patch, result.partial) != (
            branch, frontier.candidate.sha, tree, digest, partial,
        ):
            raise GateError("Stored result differs from the authenticated candidate")
    else:
        commit = git(root, "commit-tree", tree, "-p", progress.preparation,
                     "-m", "AF05 task-verified partial result" if partial else "AF05 fully verified result").stdout.decode().strip()
        result = PublishedResult(branch=branch, commit=commit, attempted=frontier.candidate.sha, tree=tree,
                                 patch=digest, partial=partial)
        files.save(filename, result)
    _write_once(files.root / ("partial.patch" if partial else "result.patch"), patch)
    actual = git(root, "rev-parse", "--verify", result.commit + "^{tree}").stdout.decode().strip()
    if actual != tree:
        raise GateError("Result commit tree differs from the independently verified candidate")
    existing = git(root, "rev-parse", "--verify", "--quiet", ref, accepted=(0, 1))
    if existing.returncode == 1:
        git(root, "update-ref", "--no-deref", ref, result.commit, "0" * 40)
    if git(root, "rev-parse", "--verify", ref).stdout.decode().strip() != result.commit:
        raise GateError("Result branch already exists at an unexpected commit")
    return result


def verify_published(files, scheduler, progress):
    if progress.result not in ("result.json", "partial.json"):
        raise GateError("Terminal session is missing its exact result record")
    result = files.read(progress.result, PublishedResult)
    root = scheduler._root(scheduler.runtime.view())
    git = scheduler.worktrees._git
    head = git(root, "rev-parse", "--verify", f"refs/heads/{result.branch}").stdout.decode().strip()
    tree = git(root, "rev-parse", "--verify", result.commit + "^{tree}").stdout.decode().strip()
    patch = _patch(root, git, progress.staged_source, tree)
    path = files.root / ("partial.patch" if result.partial else "result.patch")
    info = _entry(path, directory=False)
    if (head != result.commit or tree != result.tree or hashlib.sha256(patch).hexdigest() != result.patch
            or info.st_nlink != 1 or info.st_size != len(patch) or path.read_bytes() != patch):
        raise GateError("Published result or patch no longer identifies the verified tree")
    return result


def report(files, authorization, package, progress, scheduler=None):
    tasks, final, operations = [], [], []
    retry_path = files.root / "infra-retry.json"
    retry = (files.read(retry_path.name, InfrastructureRetry)
             if _entry(retry_path, directory=False, missing=True) is not None else None)
    provider_retries = files.provider_retries().entries
    if scheduler:
        view = scheduler.runtime.view()
        journal = Path(view.repository) / ".git" / "agentforge-scheduler"
        for task in package.order:
            state = view.tasks[task]
            row = {"id": task, "title": redact(view.task(task).title), "objective": redact(view.task(task).objective),
                   "state": state.state, "verified_candidate": state.acceptance.candidate.sha if state.acceptance else None,
                   "attempts": []}
            for record in scheduler._history(journal, task, view.plan.revision) if journal.is_dir() else ():
                diagnostics = scheduler.diagnostics(record.id)
                gates = []
                for receipt in record.receipts:
                    data = scheduler.evidence.read(receipt)
                    gates.append({"gate": data.gate_id, "outcome": data.outcome, "digest": receipt.digest,
                                  "seconds": data.duration, "diagnostic": data.diagnostic})
                row["attempts"].append({
                    "id": record.id, "model": record.request.profile.model if record.request else None,
                    "executor": record.approval.executor if record.approval else None,
                    "implementation": ((record.approval.native_version or record.approval.opencode_version)
                                       if record.approval else None),
                    "model_digest": record.approval.identity.digest if record.approval else None,
                    "modified_files": len(record.paths) if record.candidate and record.receipts else None,
                    "verification_seconds": sum(gate["seconds"] for gate in gates) if gates else None,
                    "mode": json.loads(record.prompt)["mode"] if record.prompt else None,
                    "classification": record.classification, "coding_seconds": diagnostics.get("duration_seconds"),
                    "usage": record.result.usage.model_dump() if record.result and record.result.usage else None,
                    "gates": gates, "diagnostic_category": diagnostics.get("category"),
                    "provider_errors": diagnostics.get("provider_errors", []),
                    "transport_evidence": {key: diagnostics[key] for key in (
                        "frontend_exit", "provider_exit", "transport", "cleanup", "inference", "upstream_state",
                        "upstream_finished", "transport_failures", "pipe_cleanup", "cleanup_failure",
                        "bridge", "bridge_events", "provider_connection_fault",
                        "native", "diagnostic_wire_bytes", "diagnostic_omitted",
                    ) if key in diagnostics},
                })
            tasks.append(row)
        for name, receipt, digest in progress.final_runs:
            data = scheduler.evidence.read(Receipt(id=receipt, digest=digest))
            final.append({"gate": name, "outcome": data.outcome, "seconds": data.duration, "digest": digest})
        if progress.result:
            result = files.read(progress.result, PublishedResult)
            paths = [path for item in scheduler.worktrees._committed(
                Path(view.repository), progress.preparation, result.commit,
            ) for path in item.paths()]
            operations.append({**result.model_dump(mode="json"), "application_paths": sorted(set(paths)),
                               "preparation_inputs": sorted(name for name in package.files
                                                            if name.endswith(".md") or name.startswith("verification/"))})
    data = {"session": authorization.preview.id, "authorization": fingerprint(authorization),
            "package": package.manifest.package_id, "package_digest": package.digest,
            "source": authorization.preview.source, "source_baseline": authorization.preview.baseline,
            "executor": authorization.preview.executor, "coding_image": authorization.preview.coding_image,
            "preparation": progress.preparation, "outcome": progress.outcome, "reason": progress.reason,
            "deadline": authorization.deadline.isoformat(), "max_seconds": authorization.preview.max_seconds,
            "stop_policy": authorization.preview.infrastructure,
            "infrastructure_retry_reserved_for": retry.failed_run if retry else None,
            "provider_retries": [{"task": entry.task, "after": entry.failed_run, "fault": entry.fault}
                                 for entry in provider_retries],
            "tasks": tasks, "final_gates": final, "results": operations}
    lines = [f"# AgentForge session {data['session']}", "", f"{progress.outcome} · {progress.reason}", "",
             f"Package {data['package']} · {data['package_digest']}", f"Source {data['source']} at {data['source_baseline']}",
             f"Executor {data['executor']} · {data['coding_image']}",
             f"Preparation {progress.preparation or 'unavailable'}", ""]
    if retry:
        lines += [f"Infrastructure retry allowance 1/1 reserved after attempt {retry.failed_run}.", ""]
    if provider_retries:
        lines += [f"Provider recovery reserved {len(provider_retries)}/2 session allowances."]
        lines += [f"- {entry.task} after {entry.failed_run} ({entry.fault})" for entry in provider_retries]
    for row in tasks:
        lines += [f"## {row['id']} · {row['title']}", row["objective"],
                  f"{row['state']} · {len(row['attempts'])} attempts"]
        for attempt in row["attempts"]:
            usage = attempt["usage"]
            lines.append(f"- {attempt['model'] or 'Unknown model'} · {attempt['mode']} · {attempt['classification']} · "
                         f"coding {attempt['coding_seconds'] if attempt['coding_seconds'] is not None else 'unknown'} s · "
                         f"tokens {'unknown' if not usage else str(usage)}")
            transport = attempt["transport_evidence"]
            if native := transport.get("native"):
                lines.append(f"  - Native {attempt['implementation']} · {native['terminal'] or 'termination unknown'} · "
                             f"tools {native['calls']} · failures {native['failures']} · "
                             f"model ms {native['model_ms']} · tool ms {native['tool_ms']}")
                if "turns" in native:
                    lines.append(f"  - Turns {native['turns']} · batches {native['batches']} · "
                                 f"skipped calls {native['skipped']} · protocol corrections {native['corrections']}")
                if "request_bytes_peak" in native:
                    lines.append(f"  - Request bytes initial {native['request_bytes_initial']} · peak "
                                 f"{native['request_bytes_peak']} · retained history {native['retained_history_bytes']} · "
                                 f"compactions {native['compactions']} · reclaimed {native['context_bytes_reclaimed']} bytes")
                    if limit := native["context_exhausted"]:
                        lines.append(f"  - Request exceeded context budget after compaction ({limit[0]}/{limit[1]} bytes)")
            for error in attempt["provider_errors"]:
                description = " · ".join(str(error[field]) for field in ("code", "name", "routing", "http_status", "message")
                                         if field in error)
                lines.append(f"  - Provider error · {description or error['capture']}")
            if transport.get("provider_connection_fault"):
                lines.append(f"  - Observed connection failure · {transport['provider_connection_fault']}")
            for event in transport.get("bridge_events", ()):
                if event["event"] not in ("request", "response_written", "provider_started"):
                    sequence = f" · request {event['sequence']}" if "sequence" in event else ""
                    status = f" · HTTP {event['status']}" if "status" in event else ""
                    exit_code = f" · exit {event['exit']}" if "exit" in event else ""
                    lines.append(f"  - Bridge · {event['event']}{sequence}{status}{exit_code}")
            for failure in transport.get("transport_failures", ()):
                lines.append(f"  - {failure['operation']} · {failure['exception']} · errno {failure['errno']} · "
                             f"winerror {failure['winerror']} · {failure['message']}")
            if transport.get("transport_failures") or transport.get("transport") == "UNCERTAIN":
                lines.append(f"  - Transport {transport.get('transport')} · upstream {transport.get('upstream_state')}"
                             f" · Docker cleanup {transport.get('cleanup')}")
            for gate in attempt["gates"]:
                lines.append(f"  - {gate['gate']} {gate['outcome']} in {gate['seconds']:.3f}s · {gate['diagnostic']}")
    lines.extend(f"- Final {gate['gate']} {gate['outcome']} in {gate['seconds']:.3f}s" for gate in final)
    if operations:
        result = operations[0]
        lines += ["", f"Local branch {result['branch']} at {result['commit']}",
                  "Changed application files " + ", ".join(result["application_paths"]),
                  f"Inspect the branch in {files.root / 'repo'} or use the accompanying patch."]
    lines += ["", "Machine verification does not record final human product acceptance.",
              "The original source checkout and branch remain separate."]
    return redact("\n".join(lines)) + "\n", data
