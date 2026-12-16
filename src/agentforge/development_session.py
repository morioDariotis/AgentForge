"""AF05 immutable authorization and durable local session records."""

import hmac
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, model_validator

from .agents import Executor
from .development_package import CommandCheck, DevelopmentPackage, load_package
from .docker_backend import DockerBackend
from .gate_engine import redact
from .gate_spec import GateError, TrustedModel, canonical_bytes, fingerprint
from .inference import InferencePolicy, PaidRole
from .laboratory import ENDPOINT
from .local_approval import Digest, GitSha, ImageId, RunId
from .local_model_identity import LocalIdentity, observe_identity
from .native_limits import request_budget
from .native_worker import initial_messages, request_bytes
from .prompt_builder import Excerpt, PromptBinding, _sensitive, build_prompt
from .repository import (
    _check_git_metadata,
    _directory,
    _entry,
    _git,
    inspect_repository,
)
from .runtime import Candidate, DependencyAcceptance, Review
from .scheduler import _lock
from .workspace_bundle import MAX_BUNDLE, MAX_FILE, SESSION_WRITE_MAX, paths_checked
from .workspace_settings import DesktopSettings, VerifierImage
from .worktree import _safe_paths

STATE_LIMIT = 1_048_576
SOURCE_LIMIT = 4_194_304
MAX_TREE_FILES = 512
_ATTRIBUTE_RULES = frozenset((
    b"* text=auto",
    b"*.py text eol=lf",
    b"*.json text eol=lf",
    b"*.md text eol=lf",
    b"*.ps1 text eol=crlf",
))
_SOURCE_CONFIG = frozenset((
    b"core.repositoryformatversion", b"core.filemode", b"core.bare", b"core.logallrefupdates",
    b"core.symlinks", b"core.ignorecase", b"core.autocrlf", b"core.eol", b"core.safecrlf",
    b"core.longpaths", b"user.name", b"user.email", b"commit.gpgsign",
))
_source_git = partial(_git, isolated=True)
LOCAL_RELAY = ENDPOINT
InfrastructurePolicy = Literal["stop", "retry-settled-once", "retry-provider", "retry-provider-and-pipe"]
Outcome = Literal["AUTHORIZED", "RUNNING", "SUCCESS", "PARTIAL_SUCCESS", "BLOCKED", "CANCELLED",
                  "INTERRUPTED", "BUDGET_EXHAUSTED"]


class Worker(TrustedModel):
    identity: LocalIdentity
    attempts: Annotated[int, Field(ge=1, le=4)]
    cloud_role: PaidRole | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def profile_model(self):
        return "cloud/" + self.cloud_role if self.cloud_role else "ollama/" + self.identity.model


class TaskBoundary(TrustedModel):
    task: str
    reads: tuple[str, ...]
    writes: tuple[str, ...]


class NativeImage(TrustedModel):
    id: ImageId
    version: str
    digest: Digest


class SessionPreview(TrustedModel):
    id: RunId
    source: str
    baseline: GitSha
    source_tree: GitSha
    package_digest: Digest
    settings_digest: Digest
    settings: DesktopSettings
    workers: Annotated[tuple[Worker, ...], Field(min_length=1, max_length=4)]
    source_limits: tuple[TaskBoundary, ...]
    max_seconds: Annotated[int, Field(ge=60, le=86400)]
    attempt_seconds: Annotated[int, Field(ge=10, le=300)]
    gate_seconds: Literal[30] = 30
    output_bytes: Literal[16384] = 16384
    context_bytes: Literal[16384] = 16384
    write_bytes: Literal[32768] = SESSION_WRITE_MAX
    infrastructure: InfrastructurePolicy = "stop"
    expires: datetime
    executor: Executor = Field(default="opencode", exclude_if=lambda value: value == "opencode")
    native_image: NativeImage | None = Field(default=None, exclude_if=lambda value: value is None)
    inference_policy: InferencePolicy | None = Field(default=None, exclude_if=lambda value: value is None)
    inference_ledger: RunId | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def check_executor(self):
        if (self.executor == "native") != (self.native_image is not None):
            raise ValueError("Native sessions require an exact native image and toolchain")
        if self.executor == "native" and self.infrastructure not in ("stop", "retry-settled-once"):
            raise ValueError("OpenCode provider recovery is unavailable for native sessions")
        if bool(self.inference_policy) != bool(self.inference_ledger):
            raise ValueError("An accounted inference policy must bind the workflow ledger")
        cloud = tuple(worker.cloud_role for worker in self.workers if worker.cloud_role)
        if cloud and (self.executor != "opencode" or self.inference_policy is None):
            raise ValueError("Cloud coding requires an explicitly approved OpenCode session")
        if self.inference_policy:
            policy = self.inference_policy
            expected = tuple(name for name in ("implementation", "repair", "escalation") if policy.model(name))
            if (cloud != expected or any(worker.identity != policy.route_identity(worker.cloud_role)
                                         for worker in self.workers if worker.cloud_role)
                    or (policy.mode == "CLOUD" and len(cloud) != len(self.workers))
                    or (policy.mode == "HYBRID" and (len(self.workers) == 1 or self.workers[-1].cloud_role != "escalation"))):
                raise ValueError("Worker routes differ from the approved execution profile")
        return self

    @property
    def coding_image(self):
        return self.native_image.id if self.native_image else self.settings.coding.id


class SessionAuthorization(TrustedModel):
    preview: SessionPreview
    preview_digest: Digest
    decision: Review
    started: datetime
    deadline: datetime

    def derive(self, action, binding, *, machine=False):
        return Review(reviewer="AgentForge verified gates" if machine else "AgentForge session policy",
                      reference=f"session/{action}/{binding}", parent_authorization=fingerprint(self),
                      source="machine-verification" if machine else "session-policy")


class SessionProgress(TrustedModel):
    outcome: Outcome = "AUTHORIZED"
    reason: str = "Ready"
    preparation: GitSha | None = None
    staged_source: GitSha | None = None
    # These are cursors and report references. RuntimeStore owns task acceptance.
    final_runs: tuple[tuple[str, str, str], ...] = ()
    final_pending: str | None = None
    result: str | None = None


class InfrastructureRetry(TrustedModel):
    session: Digest
    failed_run: RunId
    launch: Digest
    lifecycle: Digest


class ProviderRetry(InfrastructureRetry):
    task: str
    fault: Literal["host-relay-refused", "local-bridge-unavailable"]


class ProviderRetries(TrustedModel):
    entries: Annotated[tuple[ProviderRetry, ...], Field(max_length=2)] = ()


@dataclass(frozen=True)
class SourceSnapshot:
    head: str
    tree: str
    files: dict[str, bytes]


def source_snapshot(root: Path, package: DevelopmentPackage | None = None) -> SourceSnapshot:
    root = _directory(root)
    git_dir = root / ".git"
    _entry(git_dir, directory=True)
    _check_git_metadata(git_dir)
    if _entry(git_dir / "info" / "attributes", directory=False, missing=True) is not None:
        raise GateError("Local Git info/attributes is unsupported for source import")
    # Prevent repository setup from loading includes before the config subcommand handles --no-includes.
    keys = _source_git(root, f"--git-dir={os.devnull}", "config", "--file", str(git_dir / "config"), "--no-includes",
                       "--name-only", "--null", "--list").stdout.split(b"\0")[:-1]
    if any(key not in _SOURCE_CONFIG and not (
        (key.startswith(b"remote.") and key.rsplit(b".", 1)[-1] in (b"url", b"fetch", b"pushurl"))
        or (key.startswith(b"branch.") and key.rsplit(b".", 1)[-1] in (b"remote", b"merge"))
    ) for key in keys):
        raise GateError("Unsupported local Git configuration for source import")
    head = _source_git(root, "rev-parse", "--verify", "HEAD^{commit}").stdout.decode("ascii").strip()
    if package and (head != package.manifest.baseline or root.name != package.manifest.repository):
        raise GateError("Source repository name, cleanliness or exact baseline does not match the package")
    tree = _source_git(root, "rev-parse", head + "^{tree}").stdout.decode().strip()
    listing = _source_git(root, "ls-tree", "-r", "-l", "-z", head).stdout
    rows = listing.split(b"\x00")[:-1]
    files, sizes, total = {}, [], 0
    for row in rows:
        metadata, raw_path = row.split(b"\t", 1)
        name = raw_path.decode("utf-8")
        mode, kind, oid, size = metadata.split()
        if (mode, kind) != (b"100644", b"blob"):
            raise GateError("AF05 source supports only regular non-executable Git blobs")
        if Path(name).name.casefold() == ".gitattributes" and name != ".gitattributes":
            raise GateError("Only the exact root .gitattributes is supported for source import")
        length = int(size)
        sizes.append((name, oid, length))
        total += length
    if len(rows) > MAX_TREE_FILES or total > SOURCE_LIMIT:
        raise GateError("Source baseline exceeds the AF05 import limit")
    _safe_paths(tuple(name for name, _, _ in sizes))
    for name, oid, length in sizes:
        data = _source_git(root, "cat-file", "blob", oid.decode("ascii")).stdout
        if len(data) != length:
            raise GateError("Source Git blob changed during inspection")
        files[name] = data
    if ".gitattributes" in files:
        data = files[".gitattributes"]
        rules = data.removesuffix(b"\n").split(b"\n")
        if not set(rules) <= _ATTRIBUTE_RULES or len(rules) != len(set(rules)):
            raise GateError("Unsupported tracked .gitattributes rule")
    if files:
        # Even ignored worktree attribute files can affect Git status. Compare the effective
        # attributes of all approved paths before allowing Git to inspect the checkout.
        names = b"".join(name.encode("utf-8") + b"\0" for name in files)
        args = ("--all", "-z", "--stdin")
        committed = _source_git(root, "check-attr", f"--source={head}", *args, input_data=names).stdout
        checkout = _source_git(root, "check-attr", *args, input_data=names).stdout
        if committed != checkout:
            raise GateError("Source checkout supplies attributes outside the approved tree")
    observed = inspect_repository(root, isolated=True)
    if observed.error:
        raise GateError(observed.error)
    if not observed.valid or observed.dirty is not False or Path(observed.git_root) != root:
        raise GateError("Source repository name, cleanliness or exact baseline does not match the package")
    if observed.head != head or _source_git(root, "rev-parse", "HEAD").stdout.decode().strip() != head:
        raise GateError("Source HEAD changed during inspection")
    return SourceSnapshot(head, tree, files)


def preparation_inputs(package):
    return {path if path.startswith("verification/") else f"af-package/{path}": data
            for path, data in package.files.items() if path.endswith(".md") or path.startswith("verification/")}


def _boundaries(package, snapshot):
    inputs = preparation_inputs(package)
    if set(inputs) & snapshot.files.keys() or any(
        item.casefold().split("/")[0] in ("verification", "af-package") for item in snapshot.files
    ):
        raise GateError("Preparation inputs would overwrite an existing source path")
    _safe_paths(tuple(set(snapshot.files) | set(inputs)))
    known = {name: len(blob) for name, blob in snapshot.files.items()}
    tasks = {item.id: item for item in package.plan.tasks}
    boundaries = []
    for identifier in package.order:
        task = tasks[identifier]
        info = package.inventory.tasks[identifier]
        reads = tuple(sorted(set(info.reads) | set(task.scope)))
        if (set(info.reads) - known.keys() - set(task.scope)
                or any(
                    _sensitive(path) or Path(path).name.casefold() in (
                        ".gitattributes", "opencode.json", "opencode.jsonc", "agents.md",
                    ) for path in reads
                )):
            raise GateError("Task reads must reference supported source paths or exact writable paths")
        paths_checked(reads)
        if any(known.get(path, 0) > MAX_FILE for path in reads) or (
            sum(known.get(path, 0) for path in reads) * 4 // 3 + 32_768 > MAX_BUNDLE
        ):
            raise GateError(f"Task {identifier} exceeds the bounded coding projection")
        _check_prompt(package, task, inputs)
        boundaries.append(TaskBoundary(task=identifier, reads=reads, writes=tuple(task.scope)))
        known.update({name: SESSION_WRITE_MAX for name in task.scope})
        for gate in info.gates:
            if gate.kind == "file":
                known[gate.path] = len(gate.text.encode("utf-8"))
        for gate in info.gates:
            if isinstance(gate, CommandCheck):
                _verifier_projection(gate, inputs, known)
    for gate in package.inventory.final:
        if isinstance(gate, CommandCheck):
            _verifier_projection(gate, inputs, known)
    return tuple(boundaries)


def _check_prompt(package, task, inputs):
    baseline = package.manifest.baseline
    candidate = Candidate(sha=baseline, baseline_sha=baseline, plan_revision=package.plan.revision)
    dependencies = tuple((name, DependencyAcceptance(candidate=candidate, event_version=1)) for name in task.depends_on)
    binding = PromptBinding(project_id="0" * 32, attempt_version=10_000, candidate=candidate,
                            dependencies=dependencies, write_scope=tuple(task.scope),
                            protected=("verification", "af-package", "tests"), remaining_attempts=3)
    documents = tuple(Excerpt(origin="repository", source=f"af-package/{name}",
                              text=inputs[f"af-package/{name}"].decode("utf-8"))
                      for name in ("ARCHITECTURE.md", "ACCEPTANCE.md", task.spec))
    preview = build_prompt("initial", task, binding, limit=16_384, excerpts=documents)
    if preview.omitted or preview.truncated:
        raise GateError(f"Task {task.id} cannot carry all reviewed documents within the prompt limit")
    return preview.prompt


def _verifier_projection(gate, fixtures, known):
    sizes = {path: len(fixtures[path]) if path in fixtures else known.get(path) for path in gate.inputs}
    if any(size is None or size > MAX_FILE for size in sizes.values()) or (
        sum(sizes.values()) > MAX_BUNDLE
    ):
        raise GateError(f"Gate {gate.id} exceeds the approved verifier input projection")


def all_checks(package):
    return (*package.inventory.final, *(gate for row in package.inventory.tasks.values() for gate in row.gates))


def invocation(check: CommandCheck, verifier: VerifierImage, digest):
    return check.invocation(verifier.id, digest, verifier.python, getattr(verifier, check.kind))


def make_preview(source, package, settings, backend, *, max_seconds, attempt_seconds=120, attempts=None,
                 infrastructure: InfrastructurePolicy = "stop", executor: Executor = "opencode",
                 native_image: str | None = None, identify=observe_identity, inference=None):
    from .isolated_verifier import DockerVerifier

    settings.validate_paths()
    settings.check_tools()
    snapshot = source_snapshot(source, package)
    boundaries = _boundaries(package, snapshot)
    if (executor == "native") != (native_image is not None):
        raise GateError("Select a native image exactly when requesting native execution")
    image = native_image or settings.coding.id
    if not backend.discover() or not backend.supports_workspace_bundle(image):
        raise GateError("Approved local coding image or Docker Desktop Linux engine is unavailable")
    native = None
    if executor == "native":
        version, digest = backend.native_toolchain(image)
        native = NativeImage(id=image, version=version, digest=digest)
    elif backend.toolchain(image) != (settings.coding.opencode, settings.coding.binary_digest):
        raise GateError("Coding image toolchain differs from the reviewed settings")
    commands = []
    for check in all_checks(package):
        if isinstance(check, CommandCheck):
            if settings.verifier is None:
                raise GateError("Package command gates require a reviewed offline verifier image")
            spec = invocation(check, settings.verifier, settings.docker.digest)
            if not any((old.image, old.tool, old.tool_version) == (spec.image, spec.tool, spec.tool_version)
                       for old in commands):
                if not DockerVerifier.tools_available(backend, spec):
                    raise GateError(f"Approved offline {check.kind} verifier or toolchain is unavailable")
                commands.append(spec)
    policy = inference.policy if inference is not None else None
    local = settings.chain if policy is None or policy.mode != "CLOUD" else ()
    cloud_roles = tuple(name for name in ("implementation", "repair", "escalation")
                        if policy and policy.model(name))
    count = len(local) + len(cloud_roles)
    limits = attempts if attempts is not None else (2, *(1 for _ in range(count - 1)))
    if not 1 <= count <= 4 or len(limits) != count:
        raise GateError("Supply one attempt count per worker in the approved chain, up to four workers")
    workers = tuple(Worker(identity=identify(LOCAL_RELAY, model), attempts=limit)
                    for model, limit in zip(local, limits[:len(local)], strict=True))
    if any((row.identity.model, row.identity.endpoint) != (model, LOCAL_RELAY)
           for row, model in zip(workers, local, strict=True)):
        raise GateError("Model observation differs from the approved local model name or endpoint")
    workers += tuple(Worker(identity=policy.route_identity(role), attempts=limit, cloud_role=role)
                     for role, limit in zip(cloud_roles, limits[len(local):], strict=True))
    if native:
        inputs = preparation_inputs(package)
        for boundary in boundaries:
            task = next(item for item in package.plan.tasks if item.id == boundary.task)
            messages = initial_messages(_check_prompt(package, task, inputs), boundary.reads, boundary.writes)
            if any(len(request_bytes(worker.identity.model, messages)) > request_budget(worker.identity.context_length)
                   for worker in workers):
                raise GateError(f"Task {task.id} cannot carry its reviewed specification within native model context")
    return SessionPreview(id=uuid4().hex, source=str(_directory(source)), baseline=package.manifest.baseline,
                          source_tree=snapshot.tree, package_digest=package.digest, settings_digest=fingerprint(settings),
                          settings=settings, workers=workers, source_limits=boundaries,
                          max_seconds=max_seconds, attempt_seconds=attempt_seconds, infrastructure=infrastructure,
                          expires=datetime.now(UTC) + timedelta(minutes=15), executor=executor, native_image=native,
                          inference_policy=policy, inference_ledger=inference.ledger.id if inference else None)


class SessionFiles:
    def __init__(self, base: Path, identifier: str):
        if len(identifier) != 32 or any(char not in "0123456789abcdef" for char in identifier):
            raise GateError("Invalid session identifier")
        self.base = _directory(base)
        self.root = self.base / identifier[:16]
        self.identifier = identifier

    @property
    def package(self):
        return self.root / "package"

    def lock(self):
        return _lock(_directory(self.root) / "session.lock")

    def _key(self):
        path = _directory(self.root) / "key"
        if _entry(path, directory=False).st_size != 32 or path.lstat().st_nlink != 1:
            raise GateError("Session authentication key is invalid")
        return path.read_bytes()

    def save(self, name, model):
        body = canonical_bytes(model)
        if len(body) > STATE_LIMIT // 2:
            raise GateError("Session record exceeds its durable size bound")
        digest = hmac.digest(self._key(), body, "sha256").hex()
        DockerBackend._store(self.root / name, {"body": body.decode(), "hmac": digest})

    def read(self, name, cls):
        path = _directory(self.root) / name
        info = _entry(path, directory=False)
        if info.st_nlink != 1 or info.st_size > STATE_LIMIT:
            raise GateError("Session record exceeds its safe read boundary")
        stored = json.loads(path.read_bytes())
        body = stored["body"].encode()
        if not hmac.compare_digest(stored["hmac"], hmac.digest(self._key(), body, "sha256").hex()):
            raise GateError("Session record authentication failed")
        return cls.model_validate_json(body)

    def provider_retries(self) -> ProviderRetries:
        path = self.root / "provider-retries.json"
        return (self.read(path.name, ProviderRetries) if _entry(path, directory=False, missing=True) is not None
                else ProviderRetries())

    def authorize(self, preview, package, digest, decision):
        now = datetime.now(UTC)
        if (self.identifier != preview.id or now >= preview.expires or preview.expires > now + timedelta(minutes=15)
                or preview.package_digest != package.digest or digest != fingerprint(preview)
                or preview.settings_digest != fingerprint(preview.settings) or decision.source is not None
                or any(redact(text) != text for text in (decision.reviewer, decision.reference))):
            raise GateError("Session approval must identify the exact current preview and imported bytes")
        source = Path(preview.source)
        if self.base.is_relative_to(source) or source.is_relative_to(self.base):
            raise GateError("Session storage must be separate from the source repository")
        snapshot = source_snapshot(source, package)
        if snapshot.tree != preview.source_tree or _boundaries(package, snapshot) != preview.source_limits:
            raise GateError("Source identity or approved projection changed")
        self.root.mkdir(mode=0o700)
        with (self.root / "key").open("xb") as stream:
            stream.write(os.urandom(32))
        for name, data in package.files.items():
            path = self.package / name
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with path.open("xb") as stream:
                stream.write(data)
        authorization = SessionAuthorization(preview=preview, preview_digest=digest, decision=decision, started=now,
                                             deadline=now + timedelta(seconds=preview.max_seconds))
        self.save("authorization.json", authorization)
        self.save("progress.json", SessionProgress())
        return authorization

    def reopen(self):
        authorization = self.read("authorization.json", SessionAuthorization)
        preview = authorization.preview
        package = load_package(self.package)
        if (preview.id != self.identifier or authorization.preview_digest != fingerprint(preview)
                or preview.package_digest != package.digest or preview.settings_digest != fingerprint(preview.settings)
                or authorization.deadline != authorization.started + timedelta(seconds=preview.max_seconds)):
            raise GateError("Authorized session identity, package or deadline changed")
        return authorization, package, self.read("progress.json", SessionProgress)
