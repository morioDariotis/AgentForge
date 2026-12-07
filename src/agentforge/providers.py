"""Provider discovery and a fail-closed boundary for contained CLI adapters."""

import http.client
import ipaddress
import json
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Protocol
from urllib.parse import urlsplit

from .agents import (
    CAPABILITIES,
    AgentBlock,
    AgentEvent,
    AgentRequest,
    AgentResult,
    CapabilityEvidence,
    EventSink,
    Usage,
)
from .gate_engine import LocalExecutor, ProcessResult, redact
from .gate_spec import GateError, TrustedModel, fingerprint, path_matches, relative_path
from .portable import Text
from .runtime import Digest


class CliProbe(TrustedModel):
    executable: str | None = None
    version: str | None = None
    flags: tuple[str, ...] = ()
    problem: str | None = None


def discover_cli(name: str, subcommand: str, *, executable: str | None = None) -> CliProbe:
    if (name, subcommand) not in (("opencode", "run"), ("codex", "exec")):
        raise GateError("Unsupported CLI discovery command")
    path = executable or shutil.which(name)
    if path is None:
        return CliProbe(problem=f"{name} not found on PATH")
    executable = str(Path(path).resolve())
    with TemporaryDirectory(prefix="af-discovery-") as directory:
        isolated = {f"XDG_{key}_HOME": directory for key in ("CONFIG", "DATA", "STATE", "CACHE")}
        isolated.update(dict.fromkeys(("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"), directory))
        runner = LocalExecutor()
        version = runner.run((executable, "--version"), Path(directory), 8, 24_576, Event(), environment=isolated)
        help_ = runner.run((executable, subcommand, "--help"), Path(directory),
                           8, 65_536, Event(), environment=isolated)
    if version.exit_code != 0 or help_.exit_code != 0 or version.status != "EXITED" or help_.status != "EXITED":
        return CliProbe(executable=executable, problem="Version or capability help could not be read")
    lines = version.stdout.decode("utf-8", "replace").splitlines()
    flags = re.findall(r"(?m)^\s*(?:-[A-Za-z],\s*)?(--[\w-]+)(?=[\s,]|$)", help_.stdout.decode("utf-8", "replace"))
    return CliProbe(executable=executable, version=redact(lines[0]) if lines else None, flags=tuple(sorted(set(flags))))


def loopback(endpoint: str) -> tuple[str, int]:
    url = urlsplit(endpoint)
    if (url.scheme != "http" or url.path not in ("", "/") or url.query or url.fragment
            or url.username is not None or not url.hostname or url.port is None
            or not ipaddress.ip_address(url.hostname).is_loopback):
        raise GateError("An exact literal HTTP loopback endpoint with a port is required")
    return url.hostname, url.port


class LocalModel(TrustedModel):
    name: str
    capabilities: tuple[str, ...]
    context_length: int | None


class OllamaProbe(TrustedModel):
    executable: str | None
    endpoint: str
    version: str | None
    models: tuple[LocalModel, ...] = ()
    problem: str | None = None


def probe_ollama(endpoint: str, *, approved: bool = False) -> OllamaProbe:
    host, port = loopback(endpoint)
    executable = shutil.which("ollama")
    if not approved:
        return OllamaProbe(executable=executable, endpoint=endpoint, version=None, problem="Loopback approval required")

    def get(path: str):
        connection = http.client.HTTPConnection(host, port, timeout=3)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            payload = response.read(262_145)
            if response.status != 200 or len(payload) > 262_144:
                raise GateError("Ollama probe returned an invalid status or response size")
            return json.loads(payload)
        finally:
            connection.close()

    try:
        version = get("/api/version")["version"]
        rows = get("/api/tags")["models"]
        models = tuple(sorted((
            LocalModel(name=row["name"], capabilities=tuple(row.get("capabilities", [])),
                       context_length=row.get("details", {}).get("context_length"))
            for row in rows if not row.get("remote_host") and not row.get("remote_model") and row.get("size", 0) > 0
        ), key=lambda item: item.name))
        return OllamaProbe(executable=executable, endpoint=endpoint, version=version, models=models)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, http.client.HTTPException) as exc:
        return OllamaProbe(executable=executable, endpoint=endpoint, version=None,
                           problem=f"Ollama loopback probe failed ({type(exc).__name__})")


class LaunchSpec(TrustedModel):
    argv: tuple[str, ...]
    cwd: str
    stdin: str | None = None
    configuration: str | None = None


class LaunchProof(TrustedModel):
    request_digest: Digest
    launch_digest: Digest
    observations: tuple[CapabilityEvidence, ...]
    protected_probe: Text
    process_probe: Text


class ContainedLauncher(Protocol):
    """Trusted host boundary. Probes must exercise the same restricted configuration as launch."""

    def probe(self, request: AgentRequest, launch: LaunchSpec) -> LaunchProof: ...

    def launch(
        self, request: AgentRequest, launch: LaunchSpec, proof: LaunchProof, cancel: Event,
    ) -> ProcessResult: ...


def local_network_allowed(grants: set[tuple[str, str]], endpoint: str) -> bool:
    forbidden = {"cloud", "package_downloads", "web_search", "web_fetch", "external_filesystem"}
    return ("shell_network", endpoint) in grants and all(
        name not in forbidden and (name != "shell_network" or scope == endpoint) for name, scope in grants
    )


def blocked(reason: str, kind="external") -> AgentResult:
    return AgentResult(
        outcome="PERMISSION_REQUIRED" if kind == "permission" else "BLOCKED_EXTERNAL",
        process="not_started", block=AgentBlock(kind=kind, reason=reason),
    )


def run_contained(
    provider: str, request: AgentRequest, launch: LaunchSpec, launcher: ContainedLauncher | None,
    emit: Callable[[AgentEvent], None], cancel: Event,
) -> AgentResult:
    if cancel.is_set():
        return AgentResult(outcome="CANCELLED", process="not_started")
    if launcher is None:
        return blocked("Verified OS/provider containment is unavailable")
    if request.profile.hard_budget_microunits is not None:
        return blocked("Hard cost enforcement or reliable usage bounds are unavailable", "quota")
    grants = {(item.capability, item.scope) for item in request.profile.requested}
    approvals = {(item.grant.capability, item.grant.scope) for item in request.profile.approvals}
    if grants != approvals:
        return blocked("Some requested capabilities lack an exact approval", "permission")
    for name, scope in grants:
        if name == "repository_write":
            relative_path(scope)
            if not any(path_matches(scope, root) for root in request.scope):
                return blocked("Repository write approval exceeds the task scope", "permission")
    proof = launcher.probe(request, launch)
    if proof.request_digest != fingerprint(request) or proof.launch_digest != fingerprint(launch):
        return blocked("Containment probe does not match the exact request and invocation")
    seen = set()
    allowed = set()
    for item in proof.observations:
        key = (item.grant.capability, item.grant.scope)
        if key in seen or item.effective == "unknown" or item.probe_ref is None:
            return blocked("Capability observations are incomplete or ambiguous")
        seen.add(key)
        if item.effective == "allowed":
            allowed.add(key)
    if allowed != grants or {name for name, _ in seen} != set(CAPABILITIES):
        return blocked("Effective capabilities do not match approved scopes")
    if any((name, "*") not in seen - allowed for name in CAPABILITIES if not any(key == name for key, _ in grants)):
        return blocked("Unrequested operations lack a verified denial")
    events = EventSink(request.profile.limits.output_bytes, emit)
    events.send("startup")
    try:
        result = launcher.launch(request, launch, proof, cancel)
    except (OSError, ValueError, RuntimeError) as exc:
        events.send("diagnostic", f"Launcher interrupted ({type(exc).__name__})")
        return AgentResult(outcome="INFRA_ERROR", process="uncertain",
                           block=AgentBlock(kind="cleanup", reason="Launcher process requires reconciliation"))
    return normalize(provider, result, request.profile.limits.output_bytes, events)


def _tokens(values: dict) -> Usage | None:
    if not isinstance(values, dict):
        return None
    numbers = [values.get(name, values.get(alias)) for name, alias in (
        ("input_tokens", "input"), ("output_tokens", "output"),
    )]
    known = [number if type(number) is int and number >= 0 else None for number in numbers]
    return None if known == [None, None] else Usage(input_tokens=known[0], output_tokens=known[1])


def normalize(provider: str, result: ProcessResult, limit: int, events: EventSink) -> AgentResult:
    state = {"NOT_STARTED": "not_started", "COMPLETED": "completed", "UNCERTAIN": "uncertain"}.get(
        result.process_state, "uncertain",
    )
    if len(result.stdout) + len(result.stderr) > limit:
        events.send("diagnostic", "Provider output exceeded the capture limit")
        return AgentResult(outcome="INFRA_ERROR", process=state, exit_code=result.exit_code)
    if result.status != "EXITED" or state != "completed" or result.exit_code is None:
        outcome = {"TIMEOUT": "TIMEOUT", "INTERRUPTED": "CANCELLED"}.get(result.status, "INFRA_ERROR")
        events.send({"TIMEOUT": "timeout", "CANCELLED": "cancelled"}.get(outcome, "diagnostic"), result.detail)
        return AgentResult(outcome=outcome, process=state, exit_code=result.exit_code,
                           block=AgentBlock(kind="cleanup", reason="Process tree requires reconciliation")
                           if state == "uncertain" else None)
    if result.stderr:
        events.send("diagnostic", result.stderr.decode("utf-8", "replace"))
    usage = None
    provider_error = False
    terminal = False
    try:
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            row = json.loads(line.decode("utf-8"))
            kind = row["type"]
            if not isinstance(kind, str):
                raise TypeError("Invalid event kind")
            part = row.get("part", {}) if provider == "opencode" else row.get("item", {})
            if kind == "error" or kind == "turn.failed":
                provider_error = True
                events.send("diagnostic", "Provider reported a structured error")
            elif ((provider == "opencode" and kind == "text")
                  or (provider == "codex" and kind == "item.completed" and part.get("type") == "agent_message")):
                events.send("text", part["text"])
            elif kind in ("step_finish", "turn.completed"):
                terminal = True
                observed = _tokens(part.get("tokens", {}) if provider == "opencode" else row.get("usage", {}))
                if observed is not None:
                    usage = observed if usage is None or provider == "codex" else Usage(
                        input_tokens=(usage.input_tokens + observed.input_tokens)
                        if usage.input_tokens is not None and observed.input_tokens is not None else None,
                        output_tokens=(usage.output_tokens + observed.output_tokens)
                        if usage.output_tokens is not None and observed.output_tokens is not None else None,
                    )
                    events.send("usage", usage=observed)
            else:
                events.send("progress", "Structured provider event")
    except (ValueError, KeyError, TypeError, AttributeError):
        events.send("diagnostic", "Malformed structured provider event")
        return AgentResult(outcome="MALFORMED", process=state, exit_code=result.exit_code)
    events.send("completion")
    return AgentResult(
        outcome="INFRA_ERROR" if result.exit_code or provider_error else "EXITED" if terminal else "MALFORMED",
        exit_code=result.exit_code, process=state, usage=usage,
    )


@dataclass(frozen=True)
class OpenCodeAdapter:
    cli: CliProbe
    ollama: OllamaProbe
    launcher: ContainedLauncher | None = None

    def run(self, request: AgentRequest, prompt: bytes, emit: Callable[[AgentEvent], None], cancel: Event) -> AgentResult:
        request.check_prompt(prompt)
        if request.profile.provider != "opencode":
            raise GateError("OpenCode adapter requires an OpenCode profile")
        if self.cli.problem or not self.cli.executable or not self.cli.version or not self.cli.version.startswith("opencode v2."):
            return blocked("OpenCode v2 CLI discovery was unsuccessful")
        if not {"--format", "--model", "--standalone"}.issubset(self.cli.flags):
            return blocked("Installed OpenCode lacks the supported standalone JSON interface")
        endpoint = self.ollama.endpoint.rstrip("/")
        loopback(endpoint)
        model = request.profile.model
        details = next((item for item in self.ollama.models if f"ollama/{item.name}" == model), None)
        if self.ollama.problem or details is None or "completion" not in details.capabilities or not details.context_length:
            return blocked("Selected local completion model and its context limit are unverified")
        if request.profile.role == "worker" and "tools" not in details.capabilities:
            return blocked("Selected local model does not advertise tool use")
        if len(prompt) + 1024 > details.context_length:
            return blocked("Context exceeds the conservative local model budget")
        desired = {(item.capability, item.scope) for item in request.profile.requested}
        if not local_network_allowed(desired, endpoint):
            return blocked("Local execution requires an exact loopback-only network request", "permission")
        permissions = [{"action": "*", "resource": "*", "effect": "deny"}]
        if any(name == "repository_read" for name, _ in desired):
            permissions.extend({"action": action, "resource": "*", "effect": "allow"} for action in ("read", "glob", "grep"))
        for name, scope in sorted(desired):
            if name == "repository_write":
                permissions.extend({"action": "edit", "resource": path, "effect": "allow"} for path in (scope, scope + "/*"))
        config = json.dumps({
            "model": model, "providers": {"ollama": {"settings": {"baseURL": endpoint + "/v1"}}},
            "permissions": permissions,
        }, separators=(",", ":"), sort_keys=True)
        launch = LaunchSpec(
            argv=(self.cli.executable, "run", "--standalone", "--format", "json", "--model", model, "--",
                  prompt.decode("utf-8")),
            cwd=request.owned.root, configuration=config,
        )
        return run_contained("opencode", request, launch, self.launcher, emit, cancel)
