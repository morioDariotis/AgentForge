"""Trusted AF02 orchestration for a generic, projected Docker workspace."""

import base64
import hashlib
import json
import os
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from typing import ClassVar

from pydantic import Field, model_validator

from .acceptance import AcceptanceService, GateApproval
from .agent_profiles import preflight
from .agents import AgentBlock, AgentRequest, AgentResult, EventSink, Executor, Usage
from .diagnostics import (
    action,
    attached_events,
    bridge_events,
    failure_category,
    provider_connection_fault,
)
from .docker_backend import DockerBackend, DockerBoundaryError, DockerWriterFailure
from .gate_engine import redact
from .gate_spec import (
    CommandGate,
    FileGate,
    GateError,
    IsolatedInvocation,
    TrustedModel,
    fingerprint,
    inside,
    path_matches,
)
from .isolated_verifier import DockerVerifier
from .local_approval import reserve_approval
from .local_model_identity import LocalIdentity, observe_identity
from .native_diagnostics import native_events, native_summary, operations
from .native_limits import MAX_CONTEXT_TOKENS, request_budget
from .native_worker import (
    CORRECTIONS,
    MODEL_FAILURES,
    RESOURCE_FEEDBACK,
    initial_messages,
    request_bytes,
)
from .ollama_relay import RelayError
from .prompt_builder import PromptBinding, _sensitive
from .providers import CliProbe, LocalModel, OllamaProbe, normalize
from .repository import _directory
from .runtime import Attempt, gate_digest
from .workspace_bundle import (
    MAX_BUNDLE,
    MAX_FILE,
    MAX_FILES,
    SESSION_WRITE_MAX,
    decode,
    encode,
    paths_checked,
)
from .worktree import Change, _safe_paths


class HandoffApproval(TrustedModel):
    run_id: str
    request_digest: str
    gate_approval_digest: str
    composition_digest: str
    seed_digest: str
    image: str
    opencode_version: str | None = Field(default=None, exclude_if=lambda value: value is None)
    toolchain_digest: str
    identity: LocalIdentity
    expires: datetime
    deletions: tuple[str, ...] = ()
    host_policy_digest: str
    executor: Executor = Field(default="opencode", exclude_if=lambda value: value == "opencode")
    native_version: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def check_executor(self):
        if self.executor == "native" and (not self.native_version or self.opencode_version is not None):
            raise ValueError("Native handoff requires an exclusive native toolchain binding")
        if self.executor == "opencode" and (not self.opencode_version or self.native_version is not None):
            raise ValueError("OpenCode handoff requires an exclusive OpenCode toolchain binding")
        return self


class ExportRejected(GateError):
    """Stopped-writer export failed validation before host mutation."""


class UnsupportedOperation(DockerBoundaryError):
    """The pinned local runner has no verified operation for this request."""


def _host_policy_digest() -> str:
    directory = Path(__file__).parent
    digest = hashlib.sha256()
    for name in (
        "docker_adapter.py", "docker_backend.py", "workspace_bundle.py", "local_transport.py",
        "container_bridge.py", "ollama_relay.py", "local_model_identity.py", "local_approval.py",
        "worktree.py", "acceptance.py", "agent_profiles.py", "gate_engine.py", "providers.py",
        "gate_spec.py", "isolated_verifier.py", "diagnostics.py",
        "native_limits.py", "native_worker.py", "native_tools.py", "native_diagnostics.py",
        "inference.py",
    ):
        digest.update((directory / name).read_bytes())
    return digest.hexdigest()


@dataclass(frozen=True)
class DockerAdapter:
    executor: ClassVar[Executor] = "opencode"
    backend: DockerBackend
    service: AcceptanceService
    gates: GateApproval
    approved: HandoffApproval | None = None
    decision_digest: str = ""
    report_progress: bool = False

    def _active(self, request: AgentRequest):
        service, approval = self.service, self.gates
        view = service.runtime.view()
        task = view.task(request.task_id)
        state = view.tasks[request.task_id]
        candidate = request.candidate
        if (
            view.verification is not None or state.state != "RUNNING" or state.attempt is None
            or state.execution is None or state.execution.start_version != request.attempt_version
            or not view.matches_dependencies(task)
            or dict(request.dependencies) != state.execution.dependencies
            or request.project_id != view.project_id or candidate.plan_revision != view.plan.revision
            or candidate.baseline_sha != view.baseline_sha or request.owned != service.owned
            or Path(view.repository) != Path(request.owned.repository)
        ):
            raise GateError("Request does not identify the active approved task attempt and dependency events")
        if (
            approval.subject != "task" or approval.project_id != request.project_id
            or approval.identifier != request.task_id or approval.revision != candidate.plan_revision
            or approval.baseline_sha != candidate.baseline_sha or approval.scope != request.scope
            or approval.protected_approval is not None
            or any(not any(path_matches(scope, allowed) for allowed in task.scope) for scope in request.scope)
        ):
            raise GateError("Generic execution does not match the gate approval or task scope")
        declarations = {(item.id, item.type, item.required, gate_digest(item)) for item in task.gates}
        approved = {(item.id, item.kind, item.required, item.declaration_digest) for item in approval.gates}
        if (declarations != approved or len(approved) != len(approval.gates)
                or not any(item.required for item in approval.gates)):
            raise GateError("Generic execution requires exact independently approved gates")
        verifier = service.engine.executor
        for gate in approval.gates:
            if gate.kind == "file":
                continue
            if (not isinstance(gate, CommandGate) or not isinstance(gate.invocation, IsolatedInvocation)
                    or not isinstance(verifier, DockerVerifier) or verifier.owned != self.service.owned
                    or gate.invocation not in approval.policy.commands
                    or any(not any(path_matches(test, prefix) for prefix in approval.protected)
                           for test in gate.invocation.trusted_tests)):
                raise GateError("Generic execution requires file gates or an approved isolated command verifier")
            verifier.check(gate.invocation)
            if not verifier.backend._image_allowed(gate.invocation.image):
                raise DockerBoundaryError("The offline command verifier image is unavailable")
        return view, state

    def _projection(self, request: AgentRequest, prompt: bytes):
        request.check_prompt(prompt)
        view, state = self._active(request)
        manifest = json.loads(prompt)
        binding = PromptBinding.model_validate_json(json.dumps(manifest["binding"]))
        if (
            manifest["task"] != request.task_id or manifest["mode"] not in ("initial", "repair", "escalation")
            or (binding.project_id, binding.attempt_version, binding.candidate, binding.dependencies,
                binding.write_scope, binding.protected) != (
                request.project_id, request.attempt_version, request.candidate, request.dependencies,
                request.scope, self.gates.protected,
            )
        ):
            raise GateError("Prompt manifest does not describe this exact task, snapshot, and scope")
        profile = request.profile
        cloud = bool(profile.model and profile.model.startswith("cloud/"))
        if (profile.provider != self.executor or profile.role != "worker" or profile.model is None
                or not (profile.model.startswith("ollama/") or cloud and self.executor == "opencode"
                        and self.gates.decision.source == "session-policy")
                or profile.limits.timeout > 300):
            raise GateError("A bounded profile matching the local executor is required")
        grants = {(grant.capability, grant.scope) for grant in profile.requested}
        if grants != {(item.grant.capability, item.grant.scope) for item in profile.approvals}:
            raise GateError("The exact local capability grants require approval")
        if any(cap not in ("repository_read", "repository_write", "shell_network") for cap, _ in grants):
            raise GateError("Only projected files and the approved relay are supported")
        reads = tuple(sorted(scope for cap, scope in grants if cap == "repository_read"))
        writes = tuple(sorted(scope for cap, scope in grants if cap == "repository_write"))
        endpoints = [scope for cap, scope in grants if cap == "shell_network"]
        if len(endpoints) != 1 or not writes:
            raise GateError("An exact relay and exact writable file grants are required")
        if len(set(reads) | set(writes)) > MAX_FILES:
            raise GateError("Projected file count exceeds the workspace bound")
        paths_checked(set(reads) | set(writes))
        worktrees = self.service.worktrees
        for path in (*reads, *writes):
            if _sensitive(path) or Path(path).name.casefold() in ("opencode.json", "opencode.jsonc", "agents.md"):
                raise GateError("Sensitive paths cannot enter the agent workspace")
            worktrees._scope((Change("M", path),), None, self.gates.protected)
        worktrees._scope(tuple(Change("M", path) for path in writes), request.scope, self.gates.protected)
        prerequisites = tuple(dep.candidate.sha for _, dep in request.dependencies)
        observed = worktrees.observe(request.owned, request.candidate, request.scope,
                                     protected=self.gates.protected, prerequisites=prerequisites)
        root = Path(observed.worktree)
        tree = worktrees._tree_entries(root, request.candidate.sha)
        _safe_paths(tuple(set(tree) | set(writes)))
        for name in writes:
            if any(path_matches(other, name) or path_matches(name, other) for other in tree if other != name):
                raise GateError("Writable path collides with existing file or directory")
            if name in tree and name not in reads:
                raise GateError("Existing writable files require explicit read approval")
            if name not in tree and worktrees._git(root, "check-ignore", "--no-index", "--", name,
                                                   accepted=(0, 1)).returncode == 0:
                raise GateError("Writable path is ignored")
        worktrees._blob_rules(root, list(writes))
        if self.gates.decision.source == "session-policy":
            # Session projections use the same canonical bytes as the independent verifier,
            # even when Git checks out a reviewed text file with CRLF on the host.
            present = tuple(name for name in reads if name in tree or name not in writes)
            files = worktrees.verifier_input(request.owned, request.candidate, present, ())
            return view, state, root, files, writes, endpoints[0], observed.composition_digest
        files = {}
        for name in reads:
            if name not in tree or tree[name][0] != b"100644":
                raise GateError("Projection requires a tracked non-executable regular file")
            with inside(root, name, directory=False).open("rb") as stream:
                files[name] = stream.read(MAX_FILE + 1)
            if sum(map(len, files.values())) > MAX_BUNDLE:
                raise GateError("Projected content exceeds the workspace byte bound")
        return view, state, root, files, writes, endpoints[0], observed.composition_digest

    @staticmethod
    def _seed(files, prompt, writes, reads=None) -> bytes:
        data = {"files": json.loads(encode(files)), "prompt": prompt.decode("utf-8"), "writes": writes}
        if reads is not None:
            data["reads"] = reads
        seed = json.dumps(data, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        if len(seed) > MAX_BUNDLE:
            raise GateError("Approved prompt and workspace exceed the seed byte bound")
        return seed

    def _approved_seed(self, request, files, prompt, writes):
        if self.executor == "native":
            return self._seed(files, prompt, writes, self._native_reads(request))
        return self._seed(files, prompt, writes)

    @staticmethod
    def _native_reads(request):
        return tuple(sorted(item.scope for item in request.profile.requested if item.capability == "repository_read"))

    def preview(self, request: AgentRequest, prompt: bytes, image: str, expires: datetime, *,
                deletions: tuple[str, ...] = ()) -> HandoffApproval:
        _, state, root, files, writes, endpoint, composition = self._projection(request, prompt)
        paths_checked(deletions)
        if not set(deletions).issubset(set(writes) & files.keys()):
            raise GateError("Deletion approval must name an existing writable projected file")
        required_deletions = {
            gate.path for gate in self.gates.gates
            if isinstance(gate, FileGate) and gate.required and gate.predicate == "absent"
            and (root / gate.path).is_file()
        }
        if required_deletions - set(deletions):
            raise UnsupportedOperation(
                "An existing file must be removed to pass the gate. Explicit deletion approval is required",
            )
        if deletions and (self.executor == "native"
                          or not self.backend.supports_workspace_deletion(image, request.profile.model)):
            raise UnsupportedOperation("Scoped file deletion has not been verified for this provider")
        if not self.backend.discover() or not self.backend.supports_workspace_bundle(image):
            raise DockerBoundaryError("Provisioned generic Docker image or Linux engine is unavailable")
        verifier = self.service.engine.executor
        for gate in self.gates.gates:
            if isinstance(gate, CommandGate) and not verifier.tools_available(verifier.backend, gate.invocation):
                raise DockerBoundaryError("Pinned offline verifier toolchain is missing or could not be verified")
        version, toolchain = (self.backend.native_toolchain(image) if self.executor == "native"
                              else self.backend.toolchain(image))
        cloud = request.profile.model.startswith("cloud/")
        identity = (self.backend.cloud_identity(request.profile.model) if cloud
                    else observe_identity(endpoint, request.profile.model.removeprefix("ollama/")))
        if endpoint != identity.endpoint:
            raise GateError("The effective inference relay differs from the exact approved endpoint")
        if self.executor == "native":
            content = initial_messages(prompt, self._native_reads(request), writes,
                                       {name: len(blob) for name, blob in files.items()})
            if len(request_bytes(identity.model, content)) > request_budget(identity.context_length):
                raise UnsupportedOperation("Bound native task and repair context does not fit the approved model")
            cli = CliProbe(executable="/opt/agentforge/native_worker.py", version=f"native v{version}", flags=("duplex",))
        else:
            cli = CliProbe(executable="/usr/local/bin/opencode", version=f"opencode v{version}",
                           flags=("--standalone", "--format", "--model"))
        eligibility = preflight(
            request.profile, cli=cli,
            ollama=OllamaProbe(executable=None, endpoint=endpoint, version=identity.version, models=(
                LocalModel(name=identity.model, capabilities=("completion", "tools"),
                           context_length=identity.context_length),
            )),
        )
        if not cloud and eligibility.status != "unknown_effective_capabilities":
            raise GateError(eligibility.detail)
        # A second preview for the same attempt cannot create a fresh consumption slot.
        run_id = hashlib.sha256(json.dumps([
            request.owned.repository, request.project_id, request.task_id, request.attempt_version, state.attempt.id,
        ]).encode()).hexdigest()[:32]
        return HandoffApproval(
            run_id=run_id, request_digest=fingerprint(request), gate_approval_digest=fingerprint(self.gates),
            composition_digest=composition,
            seed_digest=hashlib.sha256(self._approved_seed(request, files, prompt, writes)).hexdigest(),
            image=image, opencode_version=version if self.executor == "opencode" else None,
            native_version=version if self.executor == "native" else None, executor=self.executor,
            toolchain_digest=toolchain, identity=identity, expires=expires,
            deletions=tuple(sorted(deletions)), host_policy_digest=_host_policy_digest(),
        )

    def _import(self, request, prompt, observation, archive, sink, cancel) -> dict:
        view, state, root, previous, writes, _, composition = self._projection(request, prompt)
        try:
            proposed = decode(archive)
        except ValueError as exc:
            raise ExportRejected("Stopped archive is invalid or exceeds its bounds") from exc
        changes = sorted(name for name in previous.keys() | proposed.keys() if previous.get(name) != proposed.get(name))
        if any(name not in writes for name in changes):
            raise ExportRejected("Stopped export changes a file outside the approved writable projection")
        if self.gates.decision.source == "session-policy" and any(
            len(proposed.get(name, b"")) > SESSION_WRITE_MAX for name in changes
        ):
            raise ExportRejected("Stopped export exceeds the session's per-file write limit")
        if previous.keys() - proposed.keys() - set(self.approved.deletions):
            raise ExportRejected("Stopped export deletes a file without explicit deletion approval")
        if (
            cancel.is_set() or observation.process_state != "COMPLETED" or observation.status != "EXITED"
            or observation.exit_code != 0 or self.approved.composition_digest != composition
            or self.approved.seed_digest != hashlib.sha256(self._approved_seed(request, previous, prompt, writes)).hexdigest()
        ):
            raise ExportRejected("Stopped export does not match the approved execution and workspace")
        result = self._observe_result(request, observation, sink)
        if result.outcome != "EXITED" or not changes:
            return {"result": (result if result.outcome != "EXITED" else
                               AgentResult(outcome="IMPLEMENTATION_FAILURE", process="completed")).model_dump(mode="json")}
        for name in changes:
            if name not in proposed:
                inside(root, name, directory=False).unlink()
                continue
            parent = root
            for component in name.split("/")[:-1]:
                parent = _directory(parent) / component
                parent.mkdir(exist_ok=True)
                _directory(parent)
            target = inside(root, name, directory=False, missing=True)
            with NamedTemporaryFile(dir=parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(proposed[name])
            try:
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
        checkpoint = self.service.worktrees.checkpoint(
            request.owned, request.scope, "Verified Docker export", protected=self.gates.protected,
            prerequisites=tuple(dep.candidate.sha for _, dep in request.dependencies),
        )
        candidate = request.candidate.model_copy(update={"sha": checkpoint})
        self.service.runtime.finish(
            request.task_id, Attempt(id=state.attempt.id, outcome="EXITED", exit_code=0),
            expected=view.version, attempt_version=request.attempt_version, candidate=candidate,
        )
        receipts = {}
        for gate in self.gates.gates:
            receipt = self.service.verify(self.gates, gate.id, candidate=candidate, cancel=cancel)
            evidence = self.service.engine.store.read(receipt)
            receipts[gate.id] = {**receipt.model_dump(), "outcome": evidence.outcome}
            if evidence.process_state == "UNCERTAIN" or cancel.is_set():
                break
        return {"result": result.model_copy(update={"claimed_paths": tuple(changes)}).model_dump(mode="json"),
                "candidate": checkpoint, "receipts": receipts}

    def _observe_result(self, request, observation, sink):
        rows = [base64.b64decode(line[11:], validate=True)
                for line in observation.stderr.splitlines() if line.startswith(b"AF03_EVENT ")]
        return normalize("opencode", replace(observation, stdout=b"\n".join(rows), stderr=b""),
                         request.profile.limits.output_bytes, sink)

    def _command(self, approval):
        return ("/usr/local/bin/python", "/opt/agentforge/generic_workspace.py", approval.identity.model,
                str(min(approval.identity.context_length, 8192)))

    def run(self, request: AgentRequest, prompt: bytes, emit, cancel: Event) -> AgentResult:
        sink = EventSink(request.profile.limits.output_bytes, emit)
        if cancel.is_set():
            return AgentResult(outcome="CANCELLED", process="not_started")
        if self.approved is None or self.decision_digest != fingerprint(self.approved):
            return AgentResult(outcome="PERMISSION_REQUIRED", process="not_started",
                               block=AgentBlock(kind="permission", reason="Approve the exact generic preview"))
        try:
            current = self.preview(request, prompt, self.approved.image, self.approved.expires,
                                   deletions=self.approved.deletions)
            if current != self.approved:
                raise GateError("Approved request, image, model, or projected content changed")
            _, _, _, files, writes, _, _ = self._projection(request, prompt)
            lock = self.service.worktrees.directory / (Path(request.owned.root).name + ".docker-writer")
            try:
                marker = lock.open("x", encoding="ascii")
            except FileExistsError as exc:
                raise GateError("Existing writer marker requires explicit reconciliation") from exc
            try:
                with marker:
                    json.dump({"run_id": current.run_id, "approval": self.decision_digest}, marker)
                    marker.flush()
                    os.fsync(marker.fileno())
                try:
                    reserve_approval(self.backend.state, current.run_id, fingerprint(current), current.expires,
                                     self.decision_digest)
                except DockerBoundaryError as exc:
                    raise GateError(str(exc)) from exc
            except BaseException:
                lock.unlink()
                raise
        except (DockerBoundaryError, OSError, RelayError) as exc:
            sink.send("diagnostic", redact(str(exc)))
            return AgentResult(outcome="BLOCKED_EXTERNAL", process="not_started")
        except (ValueError, KeyError, TypeError) as exc:
            sink.send("diagnostic", redact(str(exc)))
            return AgentResult(outcome="PERMISSION_REQUIRED", process="not_started")
        sink.send("startup")
        try:
            execution = self.backend.run_workspace(
                current.run_id, current.image, self._command(current),
                identity=current.identity, timeout=request.profile.limits.timeout,
                limit=request.profile.limits.output_bytes, cancel=cancel,
                seed=self._approved_seed(request, files, prompt, writes),
                persist=lambda result, archive: self._import(request, prompt, result, archive, sink, cancel),
                **({"progress": lambda received, completed: sink.send(
                    "progress", f"Inference requests: {completed} completed, {received} received",
                )} if self.report_progress else {}),
            )
        except DockerWriterFailure as exc:
            errors, _, _, provider_exit = attached_events(exc.result.stderr)
            category = failure_category(exc.result, errors, provider_exit)
            # The backend has saved the evidence. A failed observer must not prevent ownership handling.
            with suppress(Exception):
                sink.send("diagnostic", action(category))
            if exc.result.process_state == "UNCERTAIN":
                return AgentResult(outcome="INFRA_ERROR", process="uncertain",
                                   block=AgentBlock(kind="cleanup", reason="Reconcile the writer and relay"))
            # A settled writer is insufficient on its own: the holder and volume
            # must also have been removed before allowing any future attempt.
            if not self._cleaned(current.run_id):
                return AgentResult(outcome="INFRA_ERROR", process="uncertain",
                                   block=AgentBlock(kind="cleanup", reason="Reconcile workspace resource cleanup"))
            lock.unlink()
            if exc.result.status in ("TIMEOUT", "INTERRUPTED"):
                return AgentResult(outcome="TIMEOUT" if exc.result.status == "TIMEOUT" else "CANCELLED",
                                   process="completed")
            if self.executor == "native":
                return self._observe_result(request, exc.result, sink)
            if hasattr(exc.result, "inference"):
                recoverable = provider_connection_fault(exc.result, errors, bridge_events(exc.result.stderr), provider_exit)
                return AgentResult(outcome="BLOCKED_EXTERNAL" if not recoverable and not exc.result.inference.get("completed")
                                   else "INFRA_ERROR", process="completed", exit_code=exc.result.exit_code)
            return AgentResult(outcome="IMPLEMENTATION_FAILURE" if exc.result.status == "EXITED"
                               else "INFRA_ERROR", process="completed", exit_code=exc.result.exit_code)
        except ExportRejected as exc:
            sink.send("diagnostic", f"Export rejected: {exc}")
            if self._cleaned(current.run_id):
                lock.unlink()
                return AgentResult(outcome="INFRA_ERROR", process="completed")
            return AgentResult(outcome="INFRA_ERROR", process="uncertain",
                               block=AgentBlock(kind="cleanup", reason="Rejected export requires cleanup reconciliation"))
        except (ValueError, OSError) as exc:
            sink.send("diagnostic", str(exc))
            return AgentResult(outcome="INFRA_ERROR", process="uncertain",
                               block=AgentBlock(kind="cleanup", reason="Inspect lifecycle and worktree before retry"))
        if not execution["resources_removed"]:
            return AgentResult(outcome="INFRA_ERROR", process="uncertain",
                               block=AgentBlock(kind="cleanup", reason="Workspace cleanup needs reconciliation"))
        lock.unlink()
        return AgentResult.model_validate_json(json.dumps(execution["evidence"]["result"]))

    def _cleaned(self, run_id: str) -> bool:
        lifecycle = self.backend.state / run_id / "workspace.json"
        try:
            record = json.loads(lifecycle.read_bytes())
            return record.get("resources_removed") is True
        except (OSError, ValueError, AttributeError):
            return False


class NativeLocalAdapter(DockerAdapter):
    """Native provider observations with the common Docker and AF02 lifecycle."""

    executor = "native"

    def _command(self, approval):
        return ("/usr/local/bin/python", "/opt/agentforge/generic_workspace.py", "native", approval.identity.model,
                str(min(approval.identity.context_length, MAX_CONTEXT_TOKENS)))

    def _observe_result(self, request, observation, sink):
        summary = native_summary(native_events(observation.stderr))
        reason = summary["terminal"] if summary else None
        usage = None
        if summary:
            if summary["prompt_tokens"] is not None or summary["completion_tokens"] is not None:
                usage = Usage(input_tokens=summary["prompt_tokens"], output_tokens=summary["completion_tokens"])
            for entry in summary["events"]:
                if measure := entry.get("request"):
                    with suppress(Exception):
                        sink.send("progress", f"Turn {entry['turn']} · request {measure[0]}/{measure[1]} bytes")
                        if measure[4]:
                            sink.send("progress", f"Context compacted · reclaimed {measure[3]} bytes")
                for operation in operations(entry):
                    result = f" · {operation['error']}" if operation.get("error") else ""
                    with suppress(Exception):
                        sink.send("progress", f"Turn {entry['turn']} · {operation['tool']}{result}")
        if ((observation.status, observation.exit_code, reason) == ("EXITED", 0, "finished")
                and summary["calls"].get("finish") == 1
                and getattr(observation, "inference", {}).get("completed") == len(summary["events"]) - 1):
            sink.send("completion")
            return AgentResult(outcome="EXITED", process="completed", exit_code=0, usage=usage)
        if reason in RESOURCE_FEEDBACK:
            turns = summary["turns"]
            settled = (
                observation.status == "EXITED" and observation.exit_code == 20
                and observation.process_state == "COMPLETED" and getattr(observation, "upstream_state", None) == "SETTLED"
                and getattr(observation, "upstream_finished", None) == turns and bool(turns)
                and not getattr(observation, "failures", ())
                and all(getattr(observation, "inference", {}).get(key) == turns
                        for key in ("received", "authorized", "forwarded", "completed"))
                and all(getattr(observation, "pipe_cleanup", {}).get(pipe) == "closed"
                        for pipe in ("stdin", "stdout", "stderr"))
                and "request_bytes_peak" in summary and (reason != "context_limit" or summary["context_exhausted"])
            )
            if settled:  # Called on failure only after owned workspace cleanup was verified.
                return AgentResult(outcome="IMPLEMENTATION_FAILURE", process="completed", exit_code=20,
                                   usage=usage, resource_failure=reason)
        if observation.status == "EXITED" and observation.exit_code == 20 and reason in MODEL_FAILURES:
            return AgentResult(outcome="IMPLEMENTATION_FAILURE", process="completed", exit_code=20, usage=usage,
                               protocol_failure=reason if reason in CORRECTIONS else None)
        return AgentResult(outcome="INFRA_ERROR", process="completed", exit_code=observation.exit_code, usage=usage)
