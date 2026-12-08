"""Execute trusted gates and publish authenticated, bounded local evidence."""

import hashlib
import hmac
import os
import re
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from typing import Annotated, Literal, Protocol
from uuid import uuid4

from pydantic import Field, StringConstraints

from .gate_spec import (
    CommandGate,
    DiffGate,
    ExecutionPolicy,
    FileGate,
    GateError,
    IsolatedInvocation,
    TrustedGate,
    TrustedModel,
    authorize,
    canonical_bytes,
    fingerprint,
    inside,
    path_matches,
    relative_path,
)
from .portable import GateSpec
from .repository import _directory
from .runtime import Candidate, DependencyAcceptance, Digest, Review, gate_digest

Outcome = Literal["PASS", "FAIL", "ERROR", "TIMEOUT", "REVIEW_REQUIRED", "SKIPPED", "INTERRUPTED"]
ProcessState = Literal["NOT_STARTED", "COMPLETED", "UNCERTAIN"]
_SECRET = re.compile(
    r"(?is)-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?(?:-----END [^-\r\n]*PRIVATE KEY-----|\Z)"
    r"|(?i:\b(?:github_pat_[\w]+|gh[pousr]_[\w]+|sk-[\w-]{12,}|(?:AKIA|ASIA)[A-Z0-9]{16})\b)"
    r"|(?i:\bbearer\s+[^\s,;]+|\b(?:password|passwd|secret|token|api[_-]?key)\s*[:=]\s*"
    r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;]+)|https?://[^/\s:@]+:[^/\s@]+@)"
)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def redact(text: str) -> str:
    return _SECRET.sub("[REDACTED]", _CONTROL.sub("", text))


class GateContext(TrustedModel):
    project_id: str
    task_id: str
    attempt_version: Annotated[int, Field(gt=0)] | None
    candidate: Candidate
    dependencies: dict[str, DependencyAcceptance]
    subject: Literal["task", "milestone"] = "task"
    verification_version: Annotated[int, Field(gt=0)] | None = None
    approval_digest: Digest | None = None
    composition_digest: Digest | None = None
    verification_id: Annotated[int, Field(gt=0)] | None = None


@dataclass(frozen=True)
class Observation:
    worktree: Path
    candidate: Candidate
    changed_paths: tuple[str, ...]
    composition_digest: str | None = None


@dataclass(frozen=True)
class ProcessResult:
    status: Literal["EXITED", "ERROR", "TIMEOUT", "INTERRUPTED", "LIMIT"]
    exit_code: int | None = None
    stdout: bytes = b""
    stderr: bytes = b""
    detail: str = ""
    process_state: ProcessState | None = None
    execution_digest: str | None = None
    execution_id: str | None = None


class Executor(Protocol):
    def run(
        self, argv: tuple[str, ...], cwd: Path, timeout: float, limit: int, cancel: Event,
    ) -> ProcessResult: ...


class LocalExecutor:
    """Runs only invocations authorized by the gate service in a trusted process."""

    def run(self, argv, cwd, timeout, limit, cancel, *, supervise_group=False, environment=None):
        if cancel.is_set():
            return ProcessResult("INTERRUPTED", detail="Cancellation requested before launch", process_state="NOT_STARTED")
        # Windows needs SystemRoot for some native executables. No inherited PATH,
        # credentials, proxy variables, Python settings or Git configuration.
        env = {key: os.environ[key] for key in ("SystemRoot",) if key in os.environ}
        if environment is not None:
            env.update(environment)
        deadline = monotonic() + timeout
        grouped = supervise_group and os.name == "posix"
        try:
            process = subprocess.Popen(
                argv, cwd=cwd, env=env, shell=False, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=grouped,
            )
        except OSError as exc:
            process_state = "NOT_STARTED" if isinstance(exc, (FileNotFoundError, PermissionError)) else "UNCERTAIN"
            return ProcessResult(
                "ERROR", detail=f"Could not launch approved executable: {type(exc).__name__}",
                process_state=process_state,
            )

        buffers = [bytearray(), bytearray()]
        lock = Lock()
        limit_hit, read_error = Event(), Event()

        def capture(pipe, output):
            try:
                with pipe:
                    while chunk := pipe.read1(4096):
                        with lock:
                            if sum(map(len, buffers)) + len(chunk) > limit:
                                limit_hit.set()
                                return
                            output.extend(chunk)
            except (OSError, ValueError):
                read_error.set()

        readers = [
            Thread(target=capture, args=(pipe, output), daemon=True)
            for pipe, output in zip((process.stdout, process.stderr), buffers, strict=True)
        ]
        for reader in readers:
            reader.start()
        status = "EXITED"
        detail = ""
        while True:
            if cancel.is_set():
                status, detail = "INTERRUPTED", "Cancellation requested"
            elif limit_hit.is_set():
                status, detail = "LIMIT", "Combined output limit exceeded"
            elif read_error.is_set():
                status, detail = "ERROR", "Could not read gate output"
            elif monotonic() >= deadline:
                status, detail = "TIMEOUT", "Command deadline exceeded"
            elif process.poll() is not None and not any(reader.is_alive() for reader in readers):
                break
            else:
                cancel.wait(0.01)
                continue
            if process.poll() is None:
                try:
                    if grouped:
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                    process.wait(timeout=0.5)
                except (OSError, subprocess.TimeoutExpired):
                    detail += ". Direct process termination unconfirmed"
            elif grouped:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError:
                    detail += ". Process group termination unconfirmed"
            # Pipe readers may still be attached to a descendant process.
            with lock:
                return ProcessResult(
                    status, process.poll(), bytes(buffers[0]), bytes(buffers[1]),
                    detail=detail + ". Process tree not verified", process_state="UNCERTAIN",
                )
        return ProcessResult(status, process.returncode, bytes(buffers[0]), bytes(buffers[1]), detail, "COMPLETED")


class Artifact(TrustedModel):
    name: Literal["stdout", "stderr"]
    sha256: Digest
    size: Annotated[int, Field(ge=0, le=1_048_576)]


class Evidence(TrustedModel):
    context: GateContext
    gate_id: str
    definition_digest: Digest
    policy_digest: Digest
    argv: tuple[str, ...]
    cwd: str
    started_at: str
    ended_at: str
    duration: float
    exit_code: int | None
    outcome: Outcome
    diagnostic_code: str
    diagnostic: str
    artifacts: tuple[Artifact, ...]
    process_state: ProcessState | None = None
    execution_digest: Digest | None = None
    execution_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")] | None = None
    manual_review: Review | None = None
    manual_parent: Digest | None = None


class Receipt(TrustedModel):
    id: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
    digest: Digest


class EvidenceStore:
    """The signing key belongs to the trusted verifier and is never stored here."""

    def __init__(self, directory: Path, signing_key: bytes):
        if len(signing_key) < 32:
            raise GateError("Evidence signing requires at least 32 bytes of private key material")
        self.directory = _directory(directory)
        self._key = signing_key

    def _publish(self, evidence: Evidence, outputs: dict[str, bytes]) -> Receipt:
        record = canonical_bytes(evidence)
        if len(record) > 1_048_511:
            raise GateError("Evidence manifest exceeds its limit")
        identifier = uuid4().hex
        folder = self.directory / identifier
        _directory(self.directory)
        folder.mkdir(mode=0o700)
        for name, payload in outputs.items():
            with (folder / name).open("xb") as stream:
                stream.write(payload)
        signature = hmac.digest(self._key, record, "sha256").hex().encode("ascii")
        with (folder / "manifest").open("xb") as stream:
            stream.write(signature + b"\n" + record)
        return Receipt(id=identifier, digest=hashlib.sha256(record).hexdigest())

    def read(self, receipt: Receipt) -> Evidence:
        receipt = Receipt.model_validate(receipt.model_dump())
        folder = inside(self.directory, receipt.id, directory=True)
        manifest = inside(folder, "manifest", directory=False)
        with manifest.open("rb") as stream:
            data = stream.read(1_048_577)
        if len(data) > 1_048_576 or b"\n" not in data:
            raise GateError("Malformed evidence manifest")
        signature, record = data.split(b"\n", 1)
        expected = hmac.digest(self._key, record, "sha256").hex().encode("ascii")
        if not hmac.compare_digest(signature, expected) or hashlib.sha256(record).hexdigest() != receipt.digest:
            raise GateError("Evidence manifest authentication failed")
        evidence = Evidence.model_validate_json(record)
        for artifact in evidence.artifacts:
            path = inside(folder, artifact.name, directory=False)
            with path.open("rb") as stream:
                contents = stream.read(artifact.size + 1)
            if len(contents) != artifact.size or hashlib.sha256(contents).hexdigest() != artifact.sha256:
                raise GateError("Artifact digest mismatch")
        return evidence


class GateEngine:
    def __init__(self, store: EvidenceStore, executor: Executor):
        self.store = store
        self.executor = executor

    def run(
        self, context: GateContext, declaration: GateSpec, gate: TrustedGate,
        policy: ExecutionPolicy, observe: Callable[[], Observation], *, cancel: Event | None = None,
        skip_reason: str | None = None,
    ) -> Receipt:
        cancel = cancel if cancel is not None else Event()
        context = GateContext.model_validate_json(context.model_dump_json())
        if any(redact(text) != text for text in (context.project_id, context.task_id, gate.id, *context.dependencies)):
            raise GateError("Evidence identifiers contain suspected credentials or control characters")
        started = datetime.now(UTC)
        begin = monotonic()
        outputs = {}
        argv = ()
        cwd = ""
        exit_code = None
        execution_digest = execution_id = None
        process_state: ProcessState = "NOT_STARTED"
        definition_digest, policy_digest = fingerprint(gate), fingerprint(policy)
        try:
            before = observe()
            if before.candidate != context.candidate:
                raise GateError("Observed snapshot does not match the candidate")
            if before.composition_digest != context.composition_digest:
                raise GateError("Observed Git composition does not match the gate context")
            observed = fingerprint(before.candidate)
            directory = authorize(declaration, gate, policy, before.worktree)
            cwd = str(directory)
            if cancel.is_set():
                outcome, code, detail = "INTERRUPTED", "cancelled", "Cancellation requested"
            elif skip_reason is not None:
                if not skip_reason.strip():
                    raise GateError("A skipped gate requires an explicit reason")
                outcome, code, detail = "SKIPPED", "skipped", skip_reason
            elif isinstance(gate, CommandGate):
                isolated = isinstance(gate.invocation, IsolatedInvocation)
                argv = (gate.invocation.tool, *gate.invocation.targets) if isolated else (
                    gate.invocation.executable, *gate.invocation.arguments,
                )
                if any(redact(arg) != arg for arg in argv):
                    raise GateError("Command arguments contain suspected credentials or control characters")
                if isolated and not callable(getattr(self.executor, "run_isolated", None)):
                    raise GateError("Approved isolated verifier is unavailable")
                # An executor exception does not prove that no process started.
                process_state = "UNCERTAIN"
                result = (self.executor.run_isolated(gate, context, before, cancel) if isolated else
                          self.executor.run(argv, directory, gate.timeout, gate.max_output, cancel))
                execution_digest, execution_id = result.execution_digest, result.execution_id
                exit_code = result.exit_code
                if result.process_state is not None:
                    process_state = result.process_state
                elif result.status == "EXITED" and exit_code is not None:
                    process_state = "COMPLETED"
                outcome, code, detail = self._command_outcome(result)
                if outcome == "PASS" and process_state != "COMPLETED":
                    outcome, code, detail = "ERROR", "process_unconfirmed", "Process completion unconfirmed"
                if isolated and outcome == "PASS" and not (execution_digest and execution_id):
                    outcome, code, detail = "ERROR", "execution_unbound", "Isolated execution evidence is missing"
                if len(result.stdout) + len(result.stderr) > gate.max_output:
                    outcome, code, detail = "ERROR", "output_limit", "Executor exceeded its capture limit"
                elif result.status == "EXITED" or isolated:
                    outputs = {
                        name: redact(data.decode("utf-8", "replace")).encode("utf-8")
                        for name, data in (("stdout", result.stdout), ("stderr", result.stderr)) if data
                    }
                    if sum(map(len, outputs.values())) > gate.max_output:
                        outputs.clear()
                        outcome, code, detail = "ERROR", "output_limit", "Sanitized output exceeds policy limit"
            elif isinstance(gate, FileGate):
                outcome, code, detail = self._file_outcome(before.worktree, gate)
            elif isinstance(gate, DiffGate):
                paths = tuple(relative_path(path) for path in before.changed_paths)
                unexpected = [path for path in paths if not any(
                    path_matches(path, allowed) for allowed in gate.allowed_paths
                )]
                outcome, code, detail = (
                    ("FAIL", "diff_scope", "Changed paths outside approved prefixes") if unexpected
                    else ("PASS", "diff_scope", "All changed paths match approved prefixes")
                )
            else:
                outcome, code, detail = "REVIEW_REQUIRED", "manual_review", "Independent review required"
            after = observe()
            if (after != before or fingerprint(after.candidate) != observed
                    or gate_digest(declaration) != gate.declaration_digest
                    or fingerprint(gate) != definition_digest or fingerprint(policy) != policy_digest):
                outcome, code, detail = "ERROR", "snapshot_changed", "Candidate, definition or policy changed"
                outputs.clear()
            elif cancel.is_set() and outcome != "INTERRUPTED":
                outcome, code, detail = "INTERRUPTED", "cancelled", "Cancellation requested"
        except Exception as exc:  # noqa: BLE001 - executor and observer plugins must fail closed
            outcome, code, detail = "ERROR", "verification_error", str(exc) or type(exc).__name__
            outputs.clear()
        artifacts = tuple(
            Artifact(name=name, sha256=hashlib.sha256(data).hexdigest(), size=len(data))
            for name, data in outputs.items()
        )
        record = Evidence(
            context=context, gate_id=gate.id, definition_digest=definition_digest, policy_digest=policy_digest,
            argv=tuple(redact(arg) for arg in argv), cwd=redact(cwd),
            started_at=started.isoformat(), ended_at=datetime.now(UTC).isoformat(), duration=monotonic() - begin,
            exit_code=exit_code, outcome=outcome, diagnostic_code=code,
            diagnostic=redact(detail).encode("utf-8")[:gate.max_output].decode("utf-8", "ignore"), artifacts=artifacts,
            process_state=process_state, execution_digest=execution_digest, execution_id=execution_id,
        )
        return self.store._publish(record, outputs)

    @staticmethod
    def _command_outcome(result: ProcessResult) -> tuple[Outcome, str, str]:
        if result.status == "EXITED" and result.exit_code is not None:
            return ("PASS" if result.exit_code == 0 else "FAIL"), "exit_status", "Observed process exit status"
        if result.status in ("TIMEOUT", "INTERRUPTED"):
            return result.status, result.status.lower(), result.detail
        return "ERROR", "output_limit" if result.status == "LIMIT" else "executor_error", result.detail

    @staticmethod
    def _file_outcome(worktree: Path, gate: FileGate) -> tuple[Outcome, str, str]:
        path = inside(worktree, gate.path, directory=False, missing=True)
        if gate.predicate == "absent":
            matches = not path.exists()
        elif not path.exists():
            matches = False
        else:
            with path.open("rb") as stream:
                contents = stream.read(gate.max_bytes + 1)
            if len(contents) > gate.max_bytes:
                return "ERROR", "file_limit", "Candidate file exceeds gate byte limit"
            matches = hashlib.sha256(contents).hexdigest() == gate.sha256
        return ("PASS" if matches else "FAIL"), "file_predicate", "Compared candidate file predicate"
