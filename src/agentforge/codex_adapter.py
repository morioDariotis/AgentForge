"""Opt-in Codex CLI execution with explicit authentication, billing and consent."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Literal

from .agents import AgentEvent, AgentRequest, AgentResult
from .gate_engine import LocalExecutor
from .gate_spec import GateError, TrustedModel, fingerprint
from .portable import Text
from .providers import CliProbe, ContainedLauncher, LaunchSpec, blocked, run_contained
from .runtime import Digest

CODEX_EXEC_FLAGS = frozenset({
    "--json", "--sandbox", "--ephemeral", "--ignore-user-config", "--model", "--cd", "--config",
})
CODEX_FORBIDDEN_CAPABILITIES = frozenset({
    "shell_network", "package_downloads", "paid_api", "git_remote_write", "external_filesystem",
})


class AuthObservation(TrustedModel):
    mode: Literal["chatgpt", "api", "signed_out", "unknown"]
    billing: Literal["subscription", "api", "credits", "unknown"] = "unknown"
    billing_evidence: Text | None = None


def classify_login(status: int | None, output: str) -> AuthObservation:
    lines = {line.strip().casefold() for line in output.splitlines()}
    if status == 0 and "logged in using chatgpt" in lines:
        return AuthObservation(mode="chatgpt")
    if status == 0 and any(line.startswith(("logged in using an api key", "logged in using api key"))
                           for line in lines):
        return AuthObservation(mode="api", billing="api")
    return AuthObservation(mode="signed_out" if "not logged in" in lines else "unknown")


def probe_login(cli: CliProbe, home: Path | None = None) -> AuthObservation:
    if cli.executable is None:
        return AuthObservation(mode="unknown")
    with TemporaryDirectory(prefix="af-codex-auth-") as directory:
        environment = {"CODEX_HOME": str(home)} if home is not None else {}
        result = LocalExecutor().run(
            (cli.executable, "login", "status"), Path(directory), 8, 24_576, Event(), environment=environment,
        )
    return classify_login(result.exit_code, (result.stdout + result.stderr).decode("utf-8", "replace"))


class CloudConsent(TrustedModel):
    provider: Literal["codex"]
    profile_digest: Digest
    request_digest: Digest
    project_id: str
    manifest_digest: Digest
    decision_ref: Text
    expires: datetime

    def permits(self, request: AgentRequest, now: datetime) -> bool:
        return (
            self.expires.utcoffset() is not None and self.expires > now
            and self.profile_digest == fingerprint(request.profile) and self.request_digest == fingerprint(request)
            and self.project_id == request.project_id and self.manifest_digest == request.context_digest
        )


@dataclass(frozen=True)
class CodexAdapter:
    cli: CliProbe
    auth: AuthObservation
    consent: CloudConsent | None = None
    launcher: ContainedLauncher | None = None

    def run(self, request: AgentRequest, prompt: bytes, emit: Callable[[AgentEvent], None], cancel: Event) -> AgentResult:
        request.check_prompt(prompt)
        if request.profile.provider != "codex":
            raise GateError("Codex adapter requires a Codex profile")
        if self.consent is None or not self.consent.permits(request, datetime.now(UTC)):
            return blocked("Explicit cloud consent for this exact manifest, profile, request and limits is required",
                           "permission")
        if self.auth.mode != "chatgpt":
            return blocked("Provider-managed ChatGPT authentication is unverified", "authentication")
        if self.auth.billing != "subscription" or self.auth.billing_evidence is None:
            return blocked("Subscription allowance and credit/API exclusions are unverified", "authentication")
        if self.cli.problem or not self.cli.executable or not self.cli.version or not CODEX_EXEC_FLAGS.issubset(
            self.cli.flags
        ):
            return blocked("Installed Codex lacks the required documented noninteractive interface")
        if request.profile.model is None:
            return blocked("The consented profile must select an explicit Codex model")
        capabilities = {item.capability for item in request.profile.requested}
        if "cloud" not in capabilities or capabilities & CODEX_FORBIDDEN_CAPABILITIES:
            return blocked("Codex requires separately approved cloud transfer and restricted shell access", "permission")
        sandbox = "read-only" if request.profile.role == "architect" else "workspace-write"
        launch = LaunchSpec(
            argv=(self.cli.executable, "exec", "--json", "--ephemeral", "--ignore-user-config",
                  "--sandbox", sandbox, "--cd", request.owned.root, "--model", request.profile.model,
                  "-c", 'approval_policy="never"', "-c", 'forced_login_method="chatgpt"',
                  "-c", "sandbox_workspace_write.network_access=false", "-"),
            cwd=request.owned.root,
            stdin=prompt.decode("utf-8"),
        )
        return run_contained("codex", request, launch, self.launcher, emit, cancel)
