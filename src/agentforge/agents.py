"""Provider-independent requests, capability evidence, and execution observations."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Annotated, Literal, Protocol

from pydantic import Field, model_validator

from .gate_engine import redact
from .gate_spec import GateError, TrustedModel, inside, relative_path
from .portable import Identifier, Text
from .runtime import Candidate, DependencyAcceptance, Digest
from .worktree import Change, OwnedWorktree, Worktrees

Capability = Literal[
    "repository_read", "repository_write", "command_execution", "package_downloads",
    "web_search", "web_fetch", "shell_network", "external_filesystem", "cloud",
    "paid_api", "git_remote_write",
]
Executor = Literal["opencode", "native"]
DOCKER_EXECUTORS = ("opencode", "native")
Provider = Literal["fake", "opencode", "native", "codex"]
Role = Literal["worker", "architect"]
AgentOutcome = Literal[
    "EXITED", "IMPLEMENTATION_FAILURE", "MALFORMED", "TIMEOUT",
    "BLOCKED_EXTERNAL", "PERMISSION_REQUIRED", "CANCELLED", "INFRA_ERROR",
]
EventType = Literal["startup", "progress", "text", "diagnostic", "usage", "completion", "cancelled", "timeout"]
CAPABILITIES = (
    "repository_read", "repository_write", "command_execution", "package_downloads",
    "web_search", "web_fetch", "shell_network", "external_filesystem", "cloud",
    "paid_api", "git_remote_write",
)


class CapabilityGrant(TrustedModel):
    capability: Capability
    scope: Text


class CapabilityApproval(TrustedModel):
    grant: CapabilityGrant
    decision_ref: Text


class CapabilityEvidence(TrustedModel):
    grant: CapabilityGrant
    effective: Literal["allowed", "denied", "unknown"]
    probe_ref: Text | None = None


class Limits(TrustedModel):
    timeout: Annotated[float, Field(gt=0, le=3600)]
    output_bytes: Annotated[int, Field(gt=0, le=1_048_576)]
    context_bytes: Annotated[int, Field(gt=0, le=262_144)]


class AgentProfile(TrustedModel):
    id: Identifier
    provider: Provider
    role: Role = "worker"
    model: Text | None = None
    limits: Limits
    max_attempts: Annotated[int, Field(gt=0, le=20)] = 1
    requested: tuple[CapabilityGrant, ...] = ()
    approvals: tuple[CapabilityApproval, ...] = ()
    hard_budget_microunits: Annotated[int, Field(ge=0)] | None = None

    @model_validator(mode="after")
    def check_capabilities(self):
        requests = {(request.capability, request.scope) for request in self.requested}
        approvals = {(approval.grant.capability, approval.grant.scope) for approval in self.approvals}
        if len(requests) != len(self.requested) or len(approvals) != len(self.approvals) or approvals - requests:
            raise ValueError("Capabilities and approvals must identify unique requested scopes")
        if any(capability in ("paid_api", "git_remote_write") for capability, _ in requests):
            raise ValueError("Paid API and Git remote writes are unsupported in AF03")
        if self.role == "architect" and any(capability == "repository_write" for capability, _ in requests):
            raise ValueError("Architect profiles cannot request repository writes")
        return self


class Usage(TrustedModel):
    input_tokens: Annotated[int, Field(ge=0)] | None = None
    output_tokens: Annotated[int, Field(ge=0)] | None = None
    cost_microunits: Annotated[int, Field(ge=0)] | None = None


class AgentRequest(TrustedModel):
    project_id: Identifier
    task_id: Identifier
    attempt_version: Annotated[int, Field(gt=0)]
    candidate: Candidate
    dependencies: tuple[tuple[str, DependencyAcceptance], ...] = ()
    owned: OwnedWorktree
    scope: tuple[str, ...]
    profile: AgentProfile
    context_digest: Digest

    @model_validator(mode="after")
    def check_binding(self):
        if self.owned.baseline != self.candidate.baseline_sha:
            raise ValueError("Owned worktree and candidate baselines differ")
        if self.profile.role == "architect" and self.scope:
            raise ValueError("Architect write scope must be empty")
        if len(set(self.scope)) != len(self.scope):
            raise ValueError("Duplicate write scope")
        for path in self.scope:
            relative_path(path)
        ids = [task_id for task_id, _ in self.dependencies]
        if ids != sorted(set(ids)) or self.task_id in ids or any(
            dependency.candidate.plan_revision != self.candidate.plan_revision
            or dependency.candidate.baseline_sha != self.candidate.baseline_sha
            for _, dependency in self.dependencies
        ):
            raise ValueError("Dependency events must identify accepted snapshots in the same plan and baseline")
        return self

    def check_prompt(self, prompt: bytes) -> None:
        if len(prompt) > self.profile.limits.context_bytes or hashlib.sha256(prompt).hexdigest() != self.context_digest:
            raise GateError("Prompt exceeds limits or differs from the approved manifest")


class AgentEvent(TrustedModel):
    sequence: int
    kind: EventType
    text: str = ""
    usage: Usage | None = None


class AgentBlock(TrustedModel):
    kind: Literal["external", "permission", "authentication", "quota", "cleanup"]
    reason: Text


class AgentResult(TrustedModel):
    outcome: AgentOutcome
    exit_code: int | None = None
    process: Literal["not_started", "completed", "uncertain"]
    block: AgentBlock | None = None
    usage: Usage | None = None
    claimed_paths: tuple[str, ...] = ()
    protocol_failure: str | None = Field(default=None, exclude_if=lambda value: value is None)
    resource_failure: Literal["context_limit", "output_limit"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )


class EventSink:
    def __init__(self, budget: int, emit: Callable[[AgentEvent], None]):
        self.budget = budget
        self.emit = emit
        self.sequence = 0

    def send(self, kind: EventType, text: str = "", usage: Usage | None = None) -> None:
        value = redact(text).encode("utf-8")[:self.budget].decode("utf-8", "ignore")
        self.budget -= len(value.encode("utf-8"))
        self.sequence += 1
        self.emit(AgentEvent(sequence=self.sequence, kind=kind, text=value, usage=usage))


class Adapter(Protocol):
    def run(
        self, request: AgentRequest, prompt: bytes, emit: Callable[[AgentEvent], None], cancel: Event,
    ) -> AgentResult: ...


@dataclass(frozen=True)
class FakeAdapter:
    worktrees: Worktrees
    scenario: Literal["success", "failure", "misleading", "malformed", "timeout", "external", "permission", "cancel", "uncertain"]
    edits: tuple[tuple[str, str], ...] = ()

    def run(self, request: AgentRequest, prompt: bytes, emit: Callable[[AgentEvent], None], cancel: Event) -> AgentResult:
        request.check_prompt(prompt)
        if request.profile.provider != "fake":
            raise GateError("Fake adapter requires a fake profile")
        events = EventSink(request.profile.limits.output_bytes, emit)
        if self.scenario in ("external", "permission"):
            kind = "external" if self.scenario == "external" else "permission"
            events.send("diagnostic", f"Fixture {kind} blocker")
            return AgentResult(
                outcome="BLOCKED_EXTERNAL" if kind == "external" else "PERMISSION_REQUIRED",
                process="not_started", block=AgentBlock(kind=kind, reason=f"Fixture {kind} blocker"),
            )
        if cancel.is_set() or self.scenario == "cancel":
            events.send("cancelled")
            return AgentResult(outcome="CANCELLED", process="not_started")
        root = self.worktrees.observe(
            request.owned, request.candidate, request.scope,
            prerequisites=tuple(item.candidate.sha for _, item in request.dependencies),
        ).worktree
        events.send("startup")
        if self.scenario in ("timeout", "uncertain", "malformed"):
            events.send("timeout" if self.scenario == "timeout" else "diagnostic", self.scenario)
            return AgentResult(
                outcome={"timeout": "TIMEOUT", "uncertain": "INFRA_ERROR", "malformed": "MALFORMED"}[self.scenario],
                process="uncertain" if self.scenario == "uncertain" else "completed",
                block=AgentBlock(kind="cleanup", reason="Fixture process state unknown") if self.scenario == "uncertain" else None,
            )
        paths = tuple(name for name, _ in self.edits)
        self.worktrees._scope(tuple(Change("M", name) for name in paths), request.scope, ())
        if self.edits and request.profile.role == "architect":
            raise GateError("Architect cannot edit files")
        targets = [inside(Path(root), name, directory=False, missing=True) for name in paths]
        for path, (_, content) in zip(targets, self.edits, strict=True):
            path.write_text(content, encoding="utf-8")
        events.send("text", "PASS" if self.scenario == "misleading" else "Fixture completed")
        events.send("completion")
        failed = self.scenario in ("failure", "misleading")
        return AgentResult(
            outcome="IMPLEMENTATION_FAILURE" if failed else "EXITED",
            process="completed", exit_code=int(failed), claimed_paths=paths,
        )
