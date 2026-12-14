"""Strict TOML profiles and pure eligibility helpers."""

import json
import tomllib
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .agents import (
    CAPABILITIES,
    AgentOutcome,
    AgentProfile,
    CapabilityApproval,
    CapabilityEvidence,
    CapabilityGrant,
    Limits,
    Provider,
    Role,
)
from .codex_adapter import (
    CODEX_EXEC_FLAGS,
    CODEX_FORBIDDEN_CAPABILITIES,
    AuthObservation,
)
from .gate_spec import TrustedModel
from .portable import Identifier, Text
from .providers import CliProbe, OllamaProbe, local_network_allowed, loopback

Eligibility = Literal[
    "available", "unavailable", "unsupported", "missing_capability", "missing_consent",
    "authentication_failure", "quota_or_budget_exhaustion", "unknown_effective_capabilities",
]


class ProfileEntry(TrustedModel):
    provider: Provider
    auth: Literal["chatgpt"] | None = None
    model: Text | None = None
    role: Role = "worker"
    max_attempts: Annotated[int, Field(gt=0, le=20)] = 1
    timeout_seconds: Annotated[float, Field(gt=0, le=3600)] = 300
    output_bytes: Annotated[int, Field(gt=0, le=1_048_576)] = 65_536
    context_bytes: Annotated[int, Field(gt=0, le=262_144)] = 16_384
    hard_budget_microunits: Annotated[int, Field(ge=0)] | None = None
    requires_cloud_consent: bool | None = None
    requested: tuple[CapabilityGrant, ...] = ()
    approvals: tuple[CapabilityApproval, ...] = ()

    @model_validator(mode="after")
    def check_provider(self):
        if self.provider == "codex" and (self.auth != "chatgpt" or self.requires_cloud_consent is False):
            raise ValueError("Codex configuration requires ChatGPT auth and cloud consent")
        if self.provider != "codex" and (self.auth is not None or self.requires_cloud_consent):
            raise ValueError("Local and fake profiles do not support cloud authorization")
        return self

    def profile(self, name: str) -> AgentProfile:
        return AgentProfile(
            id=name, provider=self.provider, role=self.role, model=self.model, max_attempts=self.max_attempts,
            limits=Limits(timeout=self.timeout_seconds, output_bytes=self.output_bytes, context_bytes=self.context_bytes),
            requested=self.requested, approvals=self.approvals, hard_budget_microunits=self.hard_budget_microunits,
        )


class Chain(TrustedModel):
    profiles: Annotated[tuple[Identifier, ...], Field(min_length=1)]


class LegacyArchitect(TrustedModel):
    provider: Literal["ollama"]
    base_url: str
    model: Text

    @model_validator(mode="after")
    def check_endpoint(self):
        loopback(self.base_url)
        return self


class Profiles(TrustedModel):
    profiles: dict[Identifier, ProfileEntry]
    chains: dict[Identifier, Chain] = Field(default_factory=dict)
    architect: dict[Identifier, LegacyArchitect] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_chains(self):
        for chain in self.chains.values():
            if len(set(chain.profiles)) != len(chain.profiles) or not set(chain.profiles).issubset(self.profiles):
                raise ValueError("Chain profiles must exist and be unique")
            if any(self.profiles[name].provider == "codex" for name in chain.profiles):
                raise ValueError("Codex escalation is disabled pending independent AF07 verification")
        for name, spec in self.profiles.items():
            spec.profile(name)
        return self


def load_profiles(path: Path) -> Profiles:
    return Profiles.model_validate_json(json.dumps(tomllib.loads(path.read_text(encoding="utf-8"))))


class Preflight(TrustedModel):
    status: Eligibility
    detail: Text


def preflight(
    profile: AgentProfile, *, cli: CliProbe | None = None, ollama: OllamaProbe | None = None,
    auth: AuthObservation | None = None, consent: bool = False,
    effective: tuple[CapabilityEvidence, ...] = (), quota_exhausted: bool = False,
) -> Preflight:
    if quota_exhausted or profile.hard_budget_microunits is not None:
        return Preflight(status="quota_or_budget_exhaustion", detail="Quota exhausted or hard cost bounds unavailable")
    requested = {(item.capability, item.scope) for item in profile.requested}
    approvals = {(item.grant.capability, item.grant.scope) for item in profile.approvals}
    if requested != approvals:
        return Preflight(status="missing_capability", detail="Requested scope lacks explicit approval")
    if profile.provider == "fake":
        return Preflight(status="available", detail="Deterministic fixture adapter")
    if cli is None or cli.problem or not cli.executable or not cli.version:
        return Preflight(status="unavailable", detail="CLI could not be discovered")
    if profile.provider == "codex":
        if not CODEX_EXEC_FLAGS.issubset(cli.flags):
            return Preflight(status="unsupported", detail="Codex lacks the required noninteractive interface")
        if not consent:
            return Preflight(status="missing_consent", detail="The exact cloud-transfer manifest is unapproved")
        if auth is None or auth.mode != "chatgpt" or auth.billing != "subscription" or not auth.billing_evidence:
            return Preflight(status="authentication_failure", detail="ChatGPT login or subscription-only billing unverified")
        if not profile.model:
            return Preflight(status="unsupported", detail="An explicit Codex model is required")
        capabilities = {name for name, _ in requested}
        if "cloud" not in capabilities or capabilities & CODEX_FORBIDDEN_CAPABILITIES:
            return Preflight(status="missing_capability", detail="Codex requires cloud approval and restricted shell access")
    else:
        if profile.provider == "native" and (not cli.version.startswith("native v1.") or "duplex" not in cli.flags):
            return Preflight(status="unsupported", detail="Native worker requires the supported duplex toolchain")
        if profile.provider == "opencode" and (
            not cli.version.startswith("opencode v2.") or not {"--standalone", "--format", "--model"}.issubset(cli.flags)
        ):
            return Preflight(status="unsupported", detail="OpenCode lacks the supported standalone JSON interface")
        if ollama is None or ollama.problem or not ollama.version:
            return Preflight(status="unavailable", detail="Approved Ollama loopback inventory is unavailable")
        model = next((item for item in ollama.models if f"ollama/{item.name}" == profile.model), None)
        if model is None or not model.context_length or "completion" not in model.capabilities:
            return Preflight(status="unavailable", detail="The selected local model or context metadata is unavailable")
        if profile.role == "worker" and "tools" not in model.capabilities:
            return Preflight(status="unsupported", detail="The local worker model does not advertise tool use")
        if not local_network_allowed(requested, ollama.endpoint.rstrip("/")):
            return Preflight(status="missing_capability", detail="The local executor requires exact loopback relay approval")
    granted = {(item.grant.capability, item.grant.scope) for item in effective
               if item.effective == "allowed" and item.probe_ref}
    if not effective or requested - granted:
        return Preflight(status="unknown_effective_capabilities", detail="Scoped effective access has not been verified")
    if granted - requested:
        return Preflight(status="missing_capability", detail="Effective access exceeds approved scopes")
    denied = {item.grant.capability for item in effective
              if item.effective == "denied" and item.probe_ref and item.grant.scope == "*"}
    if set(CAPABILITIES) - {capability for capability, _ in requested} - denied:
        return Preflight(status="unknown_effective_capabilities", detail="Unrequested operations lack verified denial")
    return Preflight(status="unknown_effective_capabilities",
                     detail="Observed grants require a containment proof bound to the exact invocation")


class AttemptObservation(TrustedModel):
    profile_id: str
    outcome: AgentOutcome


def select_profile(config: Profiles, chain: str, history: tuple[AttemptObservation, ...]) -> AgentProfile | None:
    for name in config.chains[chain].profiles:
        profile = config.profiles[name].profile(name)
        failures = sum(item.profile_id == name and item.outcome == "IMPLEMENTATION_FAILURE" for item in history)
        if failures < profile.max_attempts:
            return profile
    return None
