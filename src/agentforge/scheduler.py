"""Trusted local scheduling over the AF02 runtime, worktrees, and receipts."""

import hashlib
import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from typing import Literal
from uuid import uuid4

from pydantic import Field

from .acceptance import AcceptanceService, GateApproval, ReviewTicket, _receipt
from .agent_profiles import AttemptObservation, Profiles, preflight, select_profile
from .agents import (
    DOCKER_EXECUTORS,
    AgentEvent,
    AgentProfile,
    AgentRequest,
    AgentResult,
    FakeAdapter,
)
from .diagnostics import action, public_diagnostics, read_record
from .docker_adapter import (
    DockerAdapter,
    HandoffApproval,
    NativeLocalAdapter,
    UnsupportedOperation,
)
from .docker_backend import RUN_ID, DockerBackend, DockerBoundaryError
from .gate_engine import EvidenceStore, GateEngine, Receipt, redact
from .gate_spec import (
    CommandGate,
    GateError,
    IsolatedInvocation,
    TrustedModel,
    fingerprint,
    relative_path,
)
from .isolated_verifier import DockerVerifier
from .local_model_identity import observe_identity
from .ollama_relay import RelayError
from .prompt_builder import PromptBinding, build_prompt, read_excerpt
from .readiness import progress, task_eligibility
from .repository import _directory, _entry, inspect_repository
from .runtime import (
    Attempt,
    BlockingReason,
    Candidate,
    Commit,
    Review,
    RuntimeStore,
    View,
    gate_digest,
)
from .scheduler_recovery import recover, reverify
from .worktree import OwnedWorktree, Worktrees

Mode = Literal["step", "supervised"]
Classification = Literal[
    "verification_passed", "verification_pending", "implementation_failure", "candidate_failure",
    "external", "unsupported", "permission", "cancelled", "timeout", "uncertain", "infrastructure",
]


class Schedule(TrustedModel):
    profiles: Profiles
    chain: str
    gates: dict[str, GateApproval]
    priorities: dict[str, int] = Field(default_factory=dict)
    excerpts: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    coding_image: str | None = None
    task_profiles: dict[str, Profiles] = Field(default_factory=dict, exclude_if=lambda value: not value)
    reviewed_context: dict[str, dict[str, str]] = Field(default_factory=dict, exclude_if=lambda value: not value)


class RunRecord(TrustedModel):
    id: str
    task: str
    mode: Mode
    revision: int
    policy_digest: str
    stage: Literal["preparing", "prepared", "running", "stopped", "reconcile"] = "preparing"
    owned: OwnedWorktree | None = None
    request: AgentRequest | None = None
    prompt: str | None = None
    approval: HandoffApproval | None = None
    result: AgentResult | None = None
    classification: Classification | None = None
    candidate: Candidate | None = None
    paths: tuple[str, ...] = ()
    receipts: tuple[Receipt, ...] = ()
    failures: tuple[Receipt, ...] = ()
    decision: Review | None = None


def _repair_feedback(history, previous, candidate, dependencies):
    if previous is None:
        return None
    return next((row for row in reversed(history)
                 if row.stage == "stopped" and row.classification == "candidate_failure" and row.failures
                 and row.task == previous.task and row.revision == candidate.plan_revision
                 and row.candidate == candidate and row.request
                 and row.request.project_id == previous.request.project_id
                 and dict(row.request.dependencies) == dependencies), None)


class FileOnlyVerifier:
    def run(self, argv, cwd, timeout, limit, cancel):
        raise GateError("No isolated command verifier is configured")


@contextmanager
def _lock(path: Path) -> Iterator[None]:
    existing = _entry(path, directory=False, missing=True)
    if existing is not None and existing.st_nlink != 1:
        raise GateError("Repository writer lock cannot share a file")
    with path.open("a+b") as file:
        file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise GateError("Another frontend owns the repository writer") from exc
        yield


@dataclass(frozen=True)
class Scheduler:
    runtime: RuntimeStore
    worktrees: Worktrees
    evidence: EvidenceStore
    schedule: Schedule
    coding: DockerBackend | None = None
    verifying: DockerBackend | None = None
    fixture_adapter: Callable[[AgentRequest], FakeAdapter] | None = None

    def _root(self, view: View) -> Path:
        root = _directory(Path(view.repository))
        observed = inspect_repository(root, isolated=True)
        if (not observed.valid or observed.error or observed.git_root is None or observed.head != view.baseline_sha
                or observed.dirty):
            raise GateError("Repository identity, cleanliness or accepted baseline changed")
        return root

    @contextmanager
    def _lease(self) -> Iterator[Path]:
        root = self._root(self.runtime.view())
        metadata = _directory(root / ".git")
        with _lock(metadata / "agentforge-writer.lock"):
            directory = metadata / "agentforge-scheduler"
            directory.mkdir(exist_ok=True)
            yield _directory(directory)

    @staticmethod
    def _read(path: Path) -> RunRecord | None:
        entry = _entry(path, directory=False, missing=True)
        if entry is None:
            return None
        if entry.st_nlink != 1 or entry.st_size > 2_097_152:
            raise GateError("Scheduler record is invalid or exceeds its bound")
        return RunRecord.model_validate_json(path.read_bytes())

    def _save(self, journal: Path, record: RunRecord) -> RunRecord:
        if not RUN_ID.fullmatch(record.id):
            raise GateError("Invalid scheduler attempt identity")
        payload = record.model_dump(mode="json")
        DockerBackend._store(journal / (record.id + ".json"), payload)
        DockerBackend._store(journal / "current.json", payload)
        return record

    def _update(self, journal: Path, record: RunRecord, **changes) -> RunRecord:
        return self._save(journal, record.model_copy(update=changes))

    def _history(self, journal: Path, task: str, revision: int) -> tuple[RunRecord, ...]:
        records = []
        for path in journal.glob("*.json"):
            if RUN_ID.fullmatch(path.stem):
                record = self._read(path)
                if record and (record.task, record.revision) == (task, revision):
                    records.append(record)
        return tuple(sorted(records, key=lambda record: record.request.attempt_version if record.request else 0))

    def _binding(self, task: str | None = None) -> str:
        backends = [(str(item.executable), str(item.state)) if item else None for item in (self.coding, self.verifying)]
        schedule = self.schedule
        if task in schedule.task_profiles:
            schedule = schedule.model_copy(update={
                "profiles": schedule.task_profiles[task], "task_profiles": {},
                "gates": {task: schedule.gates[task]}, "priorities": {task: schedule.priorities.get(task, 0)},
                "excerpts": {task: schedule.excerpts.get(task, ())},
                "reviewed_context": {task: schedule.reviewed_context[task]} if task in schedule.reviewed_context else {},
            })
        material = [fingerprint(schedule), str(self.runtime.path.absolute()), str(self.worktrees.directory),
                    str(self.evidence.directory), backends]
        return hashlib.sha256(json.dumps(material, separators=(",", ":")).encode()).hexdigest()

    def _approval(self, view: View, task_id: str) -> GateApproval:
        approval = self.schedule.gates.get(task_id)
        task = view.task(task_id)
        if self.schedule.task_profiles and task_id not in self.schedule.task_profiles:
            raise GateError("This task requires its own approved worker profiles")
        if (approval is None or (approval.project_id, approval.revision, approval.baseline_sha, approval.subject,
                                 approval.identifier, approval.scope) !=
                (view.project_id, view.plan.revision, view.baseline_sha, "task", task_id, tuple(task.scope))
                or approval.protected_approval is not None):
            raise GateError("Task requires exact scope and machine gate approval for the active plan")
        gates = {(gate.id, gate.kind, gate.required, gate.declaration_digest) for gate in approval.gates}
        expected = {(gate.id, gate.type, gate.required, gate_digest(gate)) for gate in task.gates}
        if gates != expected or len(approval.gates) != len(expected):
            raise GateError("Machine gate definitions do not match the authorized task")
        for gate in approval.gates:
            if isinstance(gate, CommandGate) and (
                not isinstance(gate.invocation, IsolatedInvocation) or self.verifying is None
                or gate.invocation not in approval.policy.commands
            ):
                raise GateError("Scheduler command gates require a separately approved isolated verifier")
        return approval

    def _profile(self, history: tuple[RunRecord, ...], task: str | None = None) -> AgentProfile | None:
        failures = tuple(
            AttemptObservation(profile_id=record.request.profile.id, outcome="IMPLEMENTATION_FAILURE")
            for record in history if record.request and record.classification in (
                "implementation_failure", "candidate_failure",
            )
        )
        return select_profile(self.schedule.task_profiles.get(task, self.schedule.profiles), self.schedule.chain, failures)

    def dry_run(self) -> dict:
        view = self.runtime.view()
        root = self._root(view)
        journal = root / ".git" / "agentforge-scheduler"
        active = self._read(journal / "current.json") if _entry(journal, directory=True, missing=True) else None
        accepted = view.accepted_dependencies()
        tasks = sorted(view.plan.tasks, key=lambda task: (self.schedule.priorities.get(task.id, 0), task.id))
        entries = [task_eligibility(view, task, accepted) for task in tasks]
        ready = [entry.task_id for entry in entries if entry.eligible and entry.state == "READY"]
        paused = _entry(journal / "paused", directory=False, missing=True) is not None if active else False
        history = self._history(journal, active.task, view.plan.revision)[-20:] if active else ()
        return {
            "project": view.project_id, "revision": view.plan.revision, "baseline": view.baseline_sha,
            "next": ready[0] if ready and not paused and (active is None or active.stage == "stopped") else None,
            "tasks": entries, "milestones": progress(view), "current": active,
            "profiles": self.schedule.profiles.chains[self.schedule.chain].profiles,
            "paused": paused,
            "history": tuple({
                "run": item.id, "profile": item.request.profile.id if item.request else None,
                "classification": item.classification, "candidate": item.candidate, "receipts": item.receipts,
                "usage": item.result.usage if item.result else None,
            } for item in history),
        }

    def attempt_record(self, run_id: str) -> RunRecord:
        if not RUN_ID.fullmatch(run_id):
            raise GateError("Invalid run identity")
        root = self._root(self.runtime.view())
        record = self._read(_directory(root / ".git" / "agentforge-scheduler") / (run_id + ".json"))
        if record is None or record.id != run_id:
            raise GateError("Unknown attempt")
        return record

    def repair_hint(self, mode: Mode) -> str | None:
        view = self.runtime.view()
        root = self._root(view)
        journal = root / ".git" / "agentforge-scheduler"
        if _entry(journal, directory=True, missing=True) is None:
            return None
        states = ("READY", "PLANNED") if mode == "supervised" else ("READY",)
        ready = [task.id for task in view.plan.tasks
                 if view.tasks[task.id].state in states and task_eligibility(view, task).eligible]
        if not ready:
            return None
        task = min(ready, key=lambda identifier: (self.schedule.priorities.get(identifier, 0), identifier))
        return next((row.candidate.sha for row in reversed(self._history(journal, task, view.plan.revision))
                     if row.candidate and row.classification in ("candidate_failure", "implementation_failure")), None)

    def candidate_diff(self, run_id: str) -> str:
        record = self.attempt_record(run_id)
        if record.candidate is None or record.request is None or not record.paths:
            raise GateError("There is no independently observed candidate diff for this attempt")
        approval = self._approval(self.runtime.view(), record.task)
        request = record.request
        observed = self.worktrees.observe(
            request.owned, record.candidate, request.scope, protected=approval.protected,
            prerequisites=tuple(dep.candidate.sha for _, dep in request.dependencies),
        )
        root = observed.worktree
        names = tuple(observed.changed_paths)
        budget = 262_144
        for sha in (request.candidate.sha, record.candidate.sha):
            entries = self.worktrees._tree_entries(root, sha)
            for name in names:
                if name in entries:
                    object_id = entries[name][1].decode("ascii")
                    budget -= int(self.worktrees._git(root, "cat-file", "-s", object_id).stdout)
                    if budget < 0:
                        raise GateError("Candidate diff exceeds the desktop inspection limit")
        data = self.worktrees._git(root, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--unified=2",
                                   request.candidate.sha, record.candidate.sha, "--", *names).stdout
        return redact(data.decode("utf-8", "replace"))[:65_536]

    def diagnostics(self, run_id: str) -> dict:
        record = self.attempt_record(run_id)
        category = {"implementation_failure": "implementation", "candidate_failure": "implementation",
                    "cancelled": "cancelled", "timeout": "timeout"}.get(record.classification, "infrastructure")
        result = {"run": record.id, "task": record.task, "classification": record.classification,
                  "category": category, "action": action(category), "provider_diagnostics": "unavailable"}
        if not self.coding or not record.approval:
            return result
        owner = record.approval.run_id
        if not RUN_ID.fullmatch(owner):
            raise GateError("Invalid coding ownership")
        try:
            workspace = read_record(self.coding.state / owner / "workspace.json")
            writer = workspace.get("writer")
            if workspace.get("run_id") != owner or not isinstance(writer, str) or not RUN_ID.fullmatch(writer):
                raise GateError("Invalid writer ownership")
            details = public_diagnostics(read_record(self.coding.state / writer / "execution.json"))
        except FileNotFoundError:
            return result
        report = {**result, **details, "provider_diagnostics": "available", "coding_run": owner, "writer": writer}
        if category != "infrastructure":
            report.update(category=category, action=action(category), provider_category=details["category"])
        return report

    def preflight(self, task: str) -> dict:
        view = self.runtime.view()
        root = self._root(view)
        approval = self._approval(view, task)
        journal = root / ".git" / "agentforge-scheduler"
        history = self._history(journal, task, view.plan.revision) if _entry(journal, directory=True, missing=True) else ()
        profile = self._profile(history, task)
        result = {"task": task, "eligibility": task_eligibility(view, view.task(task)), "profile": profile}
        if profile is None:
            return {**result, "status": "exhausted"}
        if profile.provider == "fake":
            return {**result, "status": preflight(profile).status if self.fixture_adapter else "unsupported"}
        if (profile.provider not in DOCKER_EXECUTORS or profile.role != "worker" or not profile.model
                or not profile.model.startswith("ollama/")):
            return {**result, "status": "unsupported"}
        requested = {(grant.capability, grant.scope) for grant in profile.requested}
        granted = {(approval.grant.capability, approval.grant.scope) for approval in profile.approvals}
        endpoints = [scope for kind, scope in requested if kind == "shell_network"]
        allowed = {"repository_read", "repository_write", "shell_network"}
        if (requested != granted or len(endpoints) != 1 or any(kind not in allowed for kind, _ in requested)
                or not any(kind == "repository_write" for kind, _ in requested)):
            return {**result, "status": "missing_capability"}
        try:
            if (self.coding is None or self.schedule.coding_image is None or not self.coding.discover()
                    or not self.coding.supports_workspace_bundle(self.schedule.coding_image)):
                return {**result, "status": "unavailable", "reason": "Provision the pinned local Docker coding image."}
            invocations = [gate.invocation for gate in approval.gates if isinstance(gate, CommandGate)]
            if invocations and (self.verifying is None or not self.verifying.discover()
                                or not all(DockerVerifier.tools_available(self.verifying, item) for item in invocations)):
                return {**result, "status": "unavailable", "reason": "Provision the pinned offline verifier toolchain."}
            inspect_toolchain = self.coding.native_toolchain if profile.provider == "native" else self.coding.toolchain
            version, toolchain = inspect_toolchain(self.schedule.coding_image)
            identity = observe_identity(endpoints[0], profile.model.removeprefix("ollama/"))
        except (DockerBoundaryError, RelayError, OSError, GateError) as exc:
            return {**result, "status": "unavailable", "reason": redact(str(exc))[:512]}
        return {**result, "status": "preview_required", profile.provider: version, "toolchain": toolchain,
                "model": identity, "verifier_images": sorted({item.image for item in invocations})}

    def _service(self, owned: OwnedWorktree) -> AcceptanceService:
        executor = DockerVerifier(self.verifying, self.worktrees, owned) if self.verifying else FileOnlyVerifier()
        return AcceptanceService(self.runtime, self.worktrees, owned, GateEngine(self.evidence, executor))

    def recover(self, run_id: str, decision: Review, *, upstream_stopped: bool = False,
                snapshot: str | None = None) -> RunRecord:
        return recover(self, run_id, decision, upstream_stopped=upstream_stopped, snapshot=snapshot)

    def reverify(self, run_id: str, decision: Review, *, cancel: Event | None = None) -> RunRecord:
        return reverify(self, run_id, decision, cancel=cancel)

    def authorize_task(self, task: str, decision: Review) -> None:
        with self._lease() as journal:
            active = self._read(journal / "current.json")
            if active and active.stage != "stopped":
                raise GateError("Existing writer requires reconciliation")
            view = self.runtime.view()
            self._approval(view, task)
            if any(redact(text) != text for text in (decision.reviewer, decision.reference)):
                raise GateError("Approval metadata contains suspected credentials or control characters")
            if view.tasks[task].approval is None:
                self.runtime.approve(task, decision, expected=view.version)
                view = self.runtime.view()
            if not task_eligibility(view, view.task(task)).eligible or self._profile(
                self._history(journal, task, view.plan.revision), task
            ) is None:
                raise GateError("Task is blocked by its state, dependencies or exhausted local profiles")
            if view.tasks[task].state != "READY":
                self.runtime.ready(task, expected=view.version)

    def prepare(self, mode: Mode, *, task: str | None = None, start: Commit | None = None,
                repair: Review | None = None) -> RunRecord:
        if mode not in ("step", "supervised"):
            raise GateError("Only Step and Supervised can prepare an attempt")
        with self._lease() as journal:
            active = self._read(journal / "current.json")
            view = self.runtime.view()
            if (active and active.stage != "stopped") or view.verification is not None or any(
                item.state == "RUNNING" for item in view.tasks.values()
            ):
                raise GateError("Existing writer or verification requires reconciliation")
            if _entry(journal / "paused", directory=False, missing=True) is not None:
                raise GateError("Scheduler is paused")
            if (mode == "supervised" and active and active.mode == "supervised"
                    and active.classification == "verification_passed" and not view.is_accepted(active.task)):
                raise GateError("Supervised queue awaits independent acceptance of its candidate")
            queue_states = ("READY", "PLANNED") if mode == "supervised" else ("READY",)
            ready = [item for item in view.plan.tasks if view.tasks[item.id].state in queue_states
                     and task_eligibility(view, item).eligible]
            if not ready:
                raise GateError("No approved READY task")
            chosen = min(ready, key=lambda item: (self.schedule.priorities.get(item.id, 0), item.id))
            if task is not None and chosen.id != task:
                raise GateError("Requested task is not first in the approved READY order")
            approval = self._approval(view, chosen.id)
            history = self._history(journal, chosen.id, view.plan.revision)
            profile = self._profile(history, chosen.id)
            if profile is None:
                raise GateError("Local attempt budget exhausted; independent human review required")
            if profile.role != "worker" or profile.provider not in (*DOCKER_EXECUTORS, "fake"):
                raise GateError("Scheduler requires a local worker profile")
            if profile.provider == "fake" and (
                not self.fixture_adapter or preflight(profile).status != "available"
            ):
                raise GateError("Fake profiles require a trusted controlled fixture")
            if profile.provider in DOCKER_EXECUTORS and (not self.coding or not self.schedule.coding_image):
                raise GateError("Local Docker backend or pinned coding image is unavailable")
            dependencies = {item: view.accepted_dependencies()[item] for item in chosen.depends_on}
            commits = sorted({item.candidate.sha for item in dependencies.values()})
            previous = next((item for item in reversed(history) if item.classification in (
                "implementation_failure", "candidate_failure",
            )), None)
            if previous is not None:
                if (repair is None or start is None or previous.candidate is None or start != previous.candidate.sha
                        or previous.request is None or dependencies != dict(previous.request.dependencies)):
                    raise GateError("Repair requires approval of the exact prior candidate and dependency events")
            elif start is None and len(commits) > 1:
                # The reviewable default only chooses a snapshot containing all prerequisites.
                root = Path(view.repository)
                start = next((sha for sha in commits if all(
                    self.worktrees._is_ancestor(root, dep, sha) for dep in commits
                )), None)
                if start is None:
                    raise GateError("Divergent prerequisites require a separately approved composition commit")
            elif start is None:
                start = commits[0] if commits else view.baseline_sha
            elif start not in (*commits, view.baseline_sha) and repair is None:
                raise GateError("A custom composition requires separate approval")
            if repair is not None and any(redact(text) != text for text in (repair.reviewer, repair.reference)):
                raise GateError("Approval metadata contains suspected credentials or control characters")
            if view.tasks[chosen.id].state != "READY":
                self.runtime.ready(chosen.id, expected=view.version)
                view = self.runtime.view()
            record = self._save(journal, RunRecord(id=uuid4().hex, task=chosen.id, mode=mode,
                                                   revision=view.plan.revision, policy_digest=self._binding(chosen.id),
                                                   decision=repair))
            owned = self.worktrees.create(Path(view.repository), view.baseline_sha, start=start,
                                          branch="af-candidate/" + record.id)
            record = self._update(journal, record, owned=owned)
            candidate = Candidate(sha=start, baseline_sha=view.baseline_sha, plan_revision=view.plan.revision)
            observed = self.worktrees.observe(owned, candidate, approval.scope, protected=approval.protected,
                                              prerequisites=tuple(commits))
            attempt = view.version + 1
            binding = PromptBinding(
                project_id=view.project_id, attempt_version=attempt, candidate=candidate,
                dependencies=tuple(sorted(dependencies.items())), write_scope=approval.scope,
                protected=approval.protected, remaining_attempts=max(0, profile.max_attempts - sum(
                    item.request is not None and item.request.profile.id == profile.id and item.classification in (
                        "implementation_failure", "candidate_failure",
                    ) for item in history
                ) - 1),
            )
            prompt_mode = "initial" if previous is None else (
                "repair" if previous.request.profile.id == profile.id else "escalation"
            )
            excerpts = []
            allowed_reads = {grant.scope for grant in profile.requested if grant.capability == "repository_read"}
            for name in self.schedule.excerpts.get(chosen.id, ()):
                if name not in allowed_reads:
                    raise GateError("Prompt excerpt requires exact repository-read approval")
                relative_path(name)
                excerpts.append(read_excerpt(observed.worktree, name))
            feedback = _repair_feedback(history, previous, candidate, dependencies)
            if profile.provider == "native" and feedback and feedback.failures:
                # The exact failed snapshot and its dependency events were checked above.
                repair_paths = sorted((set(feedback.paths) & allowed_reads) - set(self.schedule.excerpts.get(chosen.id, ())))
                for name in repair_paths[:2]:
                    if self.worktrees._tree_entries(observed.worktree, candidate.sha).get(name):
                        excerpts.append(read_excerpt(observed.worktree, name, size=2048))
            mandatory = {}
            for name, digest in self.schedule.reviewed_context.get(chosen.id, {}).items():
                if (approval.decision.source != "session-policy" or not name.startswith("af-package/")
                        or "af-package" not in approval.protected):
                    raise GateError("Mandatory prompt documents require a protected session approval")
                excerpt = read_excerpt(observed.worktree, name)
                if excerpt.truncated or hashlib.sha256(excerpt.text.encode()).hexdigest() != digest:
                    raise GateError("The reviewed context document differs from its approval")
                excerpts.append(excerpt)
                mandatory[name] = digest
            manifest = build_prompt(
                prompt_mode, chosen, binding, limit=profile.limits.context_bytes, excerpts=tuple(excerpts),
                prior_attempts=tuple(item.result for item in history[-5:] if item.result is not None),
                evidence_store=self.evidence, failures=feedback.failures if feedback else (),
                native_repair=profile.provider == "native",
            )
            if mandatory:
                context = json.loads(manifest.prompt)["context"]
                complete = {item["source"]: item["sha256"] for item in context if not item["truncated"]}
                if any(complete.get(source) != digest for source, digest in mandatory.items()):
                    raise GateError("Mandatory approved documents exceed the complete prompt budget")
            request = AgentRequest(
                project_id=view.project_id, task_id=chosen.id, attempt_version=attempt, candidate=candidate,
                dependencies=binding.dependencies, owned=owned, scope=approval.scope, profile=profile,
                context_digest=manifest.digest,
            )
            record = self._update(journal, record, request=request, prompt=manifest.prompt.decode())
            self.runtime.start(chosen.id, record.id, expected=view.version)
            handoff = None
            if profile.provider in DOCKER_EXECUTORS:
                adapter_type = NativeLocalAdapter if profile.provider == "native" else DockerAdapter
                adapter = adapter_type(self.coding, self._service(owned), approval)
                try:
                    handoff = adapter.preview(
                        request, manifest.prompt, self.schedule.coding_image, datetime.now(UTC) + timedelta(minutes=10),
                    )
                except (DockerBoundaryError, RelayError, OSError, GateError) as exc:
                    reason = "unsupported" if isinstance(exc, UnsupportedOperation) else (
                        "permission" if isinstance(exc, GateError) else "external"
                    )
                    self._finish_failed(record, reason, redact(str(exc)))
                    return self._update(journal, record, stage="stopped", classification=reason)
            return self._update(journal, record, stage="prepared", approval=handoff)

    def _finish_failed(self, record, category, detail):
        view = self.runtime.view()
        outcome = {"cancelled": "CANCELLED", "timeout": "TIMEOUT", "uncertain": "INTERRUPTED",
                   "implementation_failure": "EXITED"}.get(category, "INFRA_ERROR")
        kind = {"implementation_failure": "IMPLEMENTATION", "permission": "PERMISSION"}.get(category, "EXTERNAL")
        self.runtime.finish(
            record.task, Attempt(id=record.id, outcome=outcome, exit_code=1 if outcome == "EXITED" else None),
            expected=view.version, attempt_version=record.request.attempt_version,
            reason=BlockingReason(kind=kind, detail=(redact(detail) or category)[:512]),
        )

    def run(self, run_id: str, *, digest: str | None = None, cancel: Event | None = None,
            emit: Callable[[AgentEvent], None] = lambda _: None) -> RunRecord:
        with self._lease() as journal:
            record = self._read(journal / "current.json")
            if not record or (record.id, record.stage) != (run_id, "prepared"):
                raise GateError("No matching prepared attempt; execution cannot be replayed")
            if _entry(journal / "paused", directory=False, missing=True) is not None:
                raise GateError("Scheduler is paused")
            request = record.request
            view = self.runtime.view()
            state = view.tasks[record.task]
            approval = self._approval(view, record.task)
            if (request is None or record.prompt is None or record.policy_digest != self._binding(record.task)
                    or view.version != request.attempt_version or state.state != "RUNNING"
                    or state.attempt is None or state.attempt.id != record.id
                    or state.execution is None or state.execution.dependencies != dict(request.dependencies)
                    or not view.matches_dependencies(view.task(record.task))):
                raise GateError("Prepared request, active runtime or approvals changed")
            request.check_prompt(record.prompt.encode())
            self.worktrees.observe(request.owned, request.candidate, request.scope, protected=approval.protected,
                                   prerequisites=tuple(dep.candidate.sha for _, dep in request.dependencies))
            service = self._service(request.owned)
            if request.profile.provider in DOCKER_EXECUTORS:
                if record.approval is None or digest != fingerprint(record.approval):
                    raise GateError("Approval must match the exact Docker preview")
                adapter_type = NativeLocalAdapter if request.profile.provider == "native" else DockerAdapter
                adapter = adapter_type(self.coding, service, approval, record.approval, digest, report_progress=True)
            else:
                adapter = self.fixture_adapter(request)
                if not isinstance(adapter, FakeAdapter):
                    raise GateError("Controlled scheduler requires the existing FakeAdapter")
            record = self._update(journal, record, stage="running")
            cancellation = cancel if cancel is not None else Event()
            with self._watch_cancel(journal, record.id, cancellation):
                result = adapter.run(request, record.prompt.encode(), emit, cancellation)
                if isinstance(adapter, FakeAdapter) and result.outcome == "EXITED" and result.process == "completed":
                    sha = self.worktrees.checkpoint(
                        request.owned, request.scope, "Controlled worker checkpoint", protected=approval.protected,
                        prerequisites=tuple(dep.candidate.sha for _, dep in request.dependencies),
                    )
                    self.runtime.finish(record.task, Attempt(id=record.id, outcome="EXITED", exit_code=0),
                                        expected=view.version, attempt_version=request.attempt_version,
                                        candidate=request.candidate.model_copy(update={"sha": sha}))
                    for gate in approval.gates:
                        receipt = service.verify(approval, gate.id, cancel=cancellation)
                        if self.evidence.read(receipt).process_state == "UNCERTAIN" or cancellation.is_set():
                            break
            return self._settle(journal, record, approval, result)

    def _settle(self, journal, record, approval, result, *, reconciled=False):
        view = self.runtime.view()
        state = view.tasks[record.task]
        if (result.process == "uncertain" and not reconciled) or view.verification is not None:
            return self._update(journal, record, stage="reconcile", result=result, classification="uncertain")
        candidate = state.candidate
        receipts = failure_receipts = ()
        paths = ()
        if candidate is None:
            category = {
                "IMPLEMENTATION_FAILURE": "implementation_failure", "BLOCKED_EXTERNAL": "external",
                "PERMISSION_REQUIRED": "permission", "CANCELLED": "cancelled", "TIMEOUT": "timeout",
            }.get(result.outcome, "infrastructure")
            self._finish_failed(record, category, result.block.reason if result.block else category)
            candidate = record.request.candidate
        else:
            paths = self.worktrees.observe(
                record.request.owned, candidate, record.request.scope, protected=approval.protected,
                prerequisites=tuple(dep.candidate.sha for _, dep in record.request.dependencies),
            ).changed_paths
            required = [gate for gate in approval.gates if gate.required]
            attached = [gate for gate in required if gate.id in state.gates]
            receipts = tuple(_receipt(state.gates[gate.id].reference) for gate in attached)
            evidence = [self.evidence.read(receipt) for receipt in receipts]
            for gate, item in zip(attached, evidence, strict=True):
                runtime_verdict = "ERROR" if item.outcome == "INTERRUPTED" else item.outcome
                if (item.context.candidate != candidate or item.context.attempt_version != record.request.attempt_version
                        or item.context.approval_digest != fingerprint(approval) or item.gate_id != gate.id
                        or item.definition_digest != fingerprint(gate) or item.policy_digest != fingerprint(approval.policy)
                        or item.context.dependencies != dict(record.request.dependencies)
                        or item.context.project_id != view.project_id or item.context.task_id != record.task
                        or state.gates[gate.id].outcome != runtime_verdict):
                    raise GateError("A required receipt does not match the active candidate and approval")
            failure_receipts = tuple(receipt for receipt, item in zip(receipts, evidence, strict=True)
                                     if item.outcome == "FAIL" and item.process_state != "UNCERTAIN")
            category = "verification_pending"
            if any(item.outcome == "TIMEOUT" for item in evidence):
                category = "timeout"
            elif any(item.outcome == "ERROR" for item in evidence):
                category = "infrastructure"
            elif any(item.outcome == "INTERRUPTED" for item in evidence):
                category = "cancelled"
            elif failure_receipts:
                category = "candidate_failure"
                self.runtime.pause(record.task, BlockingReason(kind="IMPLEMENTATION", detail="Required gate failed"),
                                   expected=view.version)
            elif len(evidence) == len(required) and all(item.outcome == "PASS" for item in evidence):
                category = "verification_passed"
                if state.state != "REVIEW_REQUIRED":
                    self.runtime.request_review(record.task, expected=view.version)
        finished = self._update(journal, record, stage="stopped", result=result, classification=category,
                                receipts=receipts, failures=failure_receipts, candidate=candidate, paths=paths)
        if category in ("implementation_failure", "candidate_failure"):
            history = self._history(journal, record.task, record.revision)
            if self._profile(history, record.task) is None:
                self.runtime.pause(record.task, BlockingReason(kind="EXTERNAL", detail="Local attempts exhausted"),
                                   expected=self.runtime.view().version)
        return finished

    def review(self, run_id: str, *, ticket: ReviewTicket | None = None, decision: Review | None = None) -> ReviewTicket:
        with self._lease() as journal:
            if not RUN_ID.fullmatch(run_id):
                raise GateError("Invalid run identity")
            record = self._read(journal / (run_id + ".json"))
            active = self._read(journal / "current.json")
            if (not record or record.stage != "stopped" or record.classification != "verification_passed"
                    or not active or active.stage != "stopped" or record.request is None
                    or record.policy_digest != self._binding(record.task)):
                raise GateError("Run has no independently verifiable current review ticket")
            view = self.runtime.view()
            state = view.tasks[record.task]
            if (state.candidate != record.candidate or state.execution is None
                    or state.execution.start_version != record.request.attempt_version):
                raise GateError("Run superseded or snapshot changed")
            service = self._service(record.request.owned)
            approval = self._approval(view, record.task)
            if decision is None:
                return service.prepare_review(approval)
            if ticket is None:
                raise GateError("Independent acceptance requires the exact AF02 review ticket")
            service.accept(approval, ticket, decision)
            return ticket

    @staticmethod
    @contextmanager
    def _watch_cancel(journal: Path, identifier: str, cancellation: Event) -> Iterator[None]:
        stopped = Event()
        marker = journal / (identifier + ".cancel")
        if marker.exists():
            cancellation.set()

        def watch():
            while not stopped.is_set():
                if marker.exists():
                    cancellation.set()
                    return
                stopped.wait(0.1)

        reader = Thread(target=watch, daemon=True)
        reader.start()
        try:
            yield
        finally:
            stopped.set()
            reader.join()

    def control(self, action: Literal["pause", "cancel"], run_id: str | None = None) -> None:
        """Publish a bounded signal without waiting for the writer lease."""
        root = self._root(self.runtime.view())
        journal = _directory(root / ".git" / "agentforge-scheduler")
        if action == "pause":
            marker = journal / "paused"
        elif action == "cancel" and run_id is not None and RUN_ID.fullmatch(run_id):
            current = self._read(journal / "current.json")
            if not current or current.id != run_id or current.stage not in ("prepared", "running"):
                raise GateError("Cancellation requires the exact active attempt")
            marker = journal / (run_id + ".cancel")
        else:
            raise GateError("Invalid scheduler control")
        try:
            with marker.open("xb"):
                pass
        except FileExistsError:
            _entry(marker, directory=False)

    def resume(self, run_id: str, snapshot: str, decision: Review) -> RunRecord:
        with self._lease() as journal:
            record = self._read(journal / "current.json")
            if not record or record.id != run_id or record.stage not in ("prepared", "stopped"):
                raise GateError("Resolve the exact current attempt before authorizing resume")
            view = self.runtime.view()
            state = view.tasks[record.task]
            candidate = record.candidate or (record.request.candidate if record.request else None)
            if (candidate is None or candidate.sha != snapshot or record.policy_digest != self._binding(record.task)
                    or record.revision != view.plan.revision or view.verification is not None
                    or state.execution is None or record.request is None
                    or state.execution.dependencies != dict(record.request.dependencies)
                    or not view.matches_dependencies(view.task(record.task))):
                raise GateError("Resume requires the exact snapshot and current dependencies")
            if (record.stage == "prepared" and record.approval is not None
                    and record.approval.expires <= datetime.now(UTC)):
                raise GateError("The pending approval expired. Reconcile and prepare a fresh request.")
            if record.stage == "prepared" and (journal / (record.id + ".cancel")).exists():
                raise GateError("Reconcile the cancelled preparation before requesting fresh approval")
            if any(redact(text) != text for text in (decision.reviewer, decision.reference)):
                raise GateError("Resume metadata contains suspected credentials or control characters")
            approval = self._approval(view, record.task)
            self.worktrees.observe(record.request.owned, candidate, record.request.scope, protected=approval.protected,
                                   prerequisites=tuple(dep.candidate.sha for _, dep in record.request.dependencies))
            if state.state in ("BLOCKED", "CANCELLED", "INTERRUPTED"):
                if self._profile(self._history(journal, record.task, record.revision), record.task) is None:
                    raise GateError("Local attempts exhausted; independent human review required")
                self.runtime.resume(record.task, decision, expected=view.version)
            marker = journal / "paused"
            if _entry(marker, directory=False, missing=True) is not None:
                marker.unlink()
            return self._update(journal, record, decision=decision)
