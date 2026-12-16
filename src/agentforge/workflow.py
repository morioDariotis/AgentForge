"""Compile reviewed planning artifacts and drive the existing development session."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

from pydantic import Field

from .development_package import (
    ID,
    MAX_DOC,
    GateInventory,
    Title,
    _json,
    load_package,
    scan,
    seal_bytes,
)
from .development_session import (
    SessionFiles,
    _boundaries,
    make_preview,
    source_snapshot,
)
from .docker_backend import DockerBackend
from .gate_engine import redact
from .gate_spec import GateError, TrustedModel, fingerprint
from .local_approval import Digest
from .repository import _directory, _entry
from .session_results import MAX_PATCH, PublishedResult
from .session_runner import execute_session
from .workspace_settings import SettingsStore

DraftText = Annotated[str, Field(min_length=1, max_length=MAX_DOC)]


class ProposedTask(TrustedModel):
    id: ID
    title: Title
    objective: Title
    depends_on: tuple[ID, ...]
    writes: tuple[str, ...]
    reads: tuple[str, ...]
    acceptance: tuple[Title, ...]
    instructions: DraftText


class Proposal(TrustedModel):
    version: Literal[1] = 1
    id: ID
    name: Title
    milestone: ID
    architecture: DraftText
    requirements: DraftText
    tasks: Annotated[tuple[ProposedTask, ...], Field(min_length=1, max_length=24)]
    milestone_spec: str | None = None
    spec_digest: Digest | None = None


def _read(path, limit):
    _directory(path.parent)
    info = _entry(path, directory=False)
    if info.st_nlink != 1 or info.st_size > limit:
        raise GateError("Workflow artifact exceeds its safe read boundary")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) != info.st_size:
        raise GateError("Workflow artifact changed during review")
    return data


def import_proposal(raw):
    if len(raw.encode()) > 128 * 1024:
        raise GateError("Planning artifact is too large")
    return Proposal.model_validate_json(_json(raw))


def milestone_text(source, path):
    snapshot = source_snapshot(source)
    if path not in snapshot.files or not path.endswith(".md"):
        raise GateError("Choose a Markdown specification tracked at the clean source baseline")
    data = snapshot.files[path]
    text = data.decode("utf-8")
    if len(data) > 16_384 or redact(text) != text:
        raise GateError("The milestone specification exceeds the approved text boundary")
    return text, hashlib.sha256(data).hexdigest()


def spec_kit_artifacts(folder):
    """Read the three operator-selected Spec Kit outputs as proposal context."""
    parts = []
    for name in ("spec.md", "plan.md", "tasks.md"):
        data = _read(folder / name, 16_384)
        text = data.decode("utf-8")
        if redact(text) != text:
            raise GateError(f"Remove sensitive text from {name} before using it as context")
        parts.append(f"## {name}\n{text}")
    return "\n\n".join(parts)


def seed_proposal(source, catalog, spec=None):
    source = _directory(source)
    template = load_package(catalog)
    source_snapshot(source, template)
    digest = milestone_text(source, spec)[1] if spec else None
    return Proposal(
        id=template.manifest.package_id, name=template.manifest.name,
        milestone=template.plan.milestones[0].id,
        architecture=template.files["ARCHITECTURE.md"].decode(),
        requirements=template.files["ACCEPTANCE.md"].decode(),
        milestone_spec=spec, spec_digest=digest,
        tasks=tuple(ProposedTask(
            id=task.id, title=task.title, objective=task.objective, depends_on=tuple(task.depends_on),
            writes=tuple(task.scope), reads=template.inventory.tasks[task.id].reads,
            acceptance=tuple(task.acceptance), instructions=template.files[task.spec].decode(),
        ) for task in template.plan.tasks),
    )


def compile_proposal(source, proposal, catalog):
    source = _directory(source)
    snapshot = source_snapshot(source)
    if bool(proposal.milestone_spec) != bool(proposal.spec_digest):
        raise GateError("The milestone path and digest must be supplied together")
    architecture = proposal.architecture
    if proposal.milestone_spec:
        data = snapshot.files.get(proposal.milestone_spec)
        if not data or hashlib.sha256(data).hexdigest() != proposal.spec_digest:
            raise GateError("The tracked milestone specification differs from the proposal")
        architecture += f"\n\nSource milestone: {proposal.milestone_spec} (SHA-256 {proposal.spec_digest}).\n"
    materials = scan(catalog)
    if "manifest.toml" in materials:
        template = load_package(catalog)
        if (template.manifest.baseline, template.manifest.repository) != (snapshot.head, source.name):
            raise GateError("The sealed gate package identifies a different source baseline")
        materials = {name: data for name, data in template.files.items()
                     if name == "gates.json" or name.startswith("verification/")}
        scopes = {task.id: tuple(task.scope) for task in template.plan.tasks}
        if {task.id: task.writes for task in proposal.tasks} != scopes:
            raise GateError("The proposal changes the reviewed sealed write scopes")
    elif any(name != "gates.json" and not name.startswith("verification/") for name in materials):
        raise GateError("The verification folder accepts gates.json and verifier fixtures only")
    if "gates.json" not in materials:
        raise GateError("Choose a verification folder containing gates.json")
    inventory = GateInventory.model_validate_json(_json(materials["gates.json"]))
    if set(inventory.tasks) != {task.id for task in proposal.tasks}:
        raise GateError("Proposal tasks must match the independent gate inventory")
    tasks = []
    files = {**materials, "ARCHITECTURE.md": architecture.encode(), "ACCEPTANCE.md": proposal.requirements.encode()}
    for task in proposal.tasks:
        row = inventory.tasks[task.id]
        if task.reads != row.reads:
            raise GateError(f"Proposed reads differ from the verifier inventory for {task.id}")
        spec = f"tasks/{task.id}.md"
        files[spec] = task.instructions.encode()
        tasks.append({"id": task.id, "milestone": proposal.milestone, "title": task.title,
                      "objective": task.objective, "spec": spec, "depends_on": task.depends_on,
                      "scope": task.writes, "acceptance": task.acceptance,
                      "gates": [gate.declaration().model_dump(mode="json") for gate in row.gates]})
    plan = {"schema_version": 1, "revision": 1,
            "milestones": [{"id": proposal.milestone, "title": proposal.name}], "tasks": tasks}
    files["plan.json"] = (json.dumps(plan, ensure_ascii=False, indent=2) + "\n").encode()
    package = seal_bytes(files, repository=source.name, baseline=snapshot.head,
                         identifier=proposal.id, name=proposal.name, version="1.0")
    _boundaries(package, snapshot)
    return package


class Disposition(TrustedModel):
    session: str
    decision: Literal["accept", "reject"]
    reviewer: Title
    result: PublishedResult


class Workflow:
    def __init__(self, desktop_state):
        self.settings = SettingsStore(desktop_state)
        self.base = desktop_state.parent / "workflow-sessions"

    def _root(self, source):
        parent = _directory(self.base.parent)
        root = parent / self.base.name
        if root.is_relative_to(source) or source.is_relative_to(root):
            raise GateError("Choose a repository separate from workflow session storage")
        root.mkdir(mode=0o700, exist_ok=True)
        return _directory(root)

    def preview(self, source, package, *, executor, native_image, attempts, seconds, attempt_seconds):
        source = _directory(source)
        settings = self.settings.load()
        if settings is None:
            raise GateError("Save reviewed local tools and model chain in Desktop Settings first")
        if len(attempts) != len(settings.settings.chain):
            raise GateError("Supply one attempt count per model in the reviewed local chain")
        with TemporaryDirectory(prefix="preview-", dir=self._root(source)) as folder:
            backend = DockerBackend(Path(settings.settings.docker.path), Path(folder))
            return make_preview(source, package, settings.settings, backend, max_seconds=seconds,
                                attempts=attempts, executor=executor, native_image=native_image,
                                attempt_seconds=attempt_seconds)

    def run(self, preview, package, digest, cancel, emit):
        settings = self.settings.load()
        if settings is None or settings.settings != preview.settings:
            raise GateError("Desktop settings changed. Prepare a fresh session preview.")
        files = SessionFiles(self._root(Path(preview.source)), preview.id)
        files.authorize(preview, package, digest, settings.settings.decision("workflow-session"))
        execute_session(files, cancel=cancel, emit=emit)
        return self.inspect(preview.id)

    def inspect(self, identifier):
        files = SessionFiles(self.base, identifier)
        authorization, _, progress = files.reopen()
        result, patch = None, ""
        if progress.result:
            execute_session(files, resume=True, emit=lambda _: None)
            result = files.read(progress.result, PublishedResult)
            data = _read(files.root / ("partial.patch" if result.partial else "result.patch"), MAX_PATCH)
            if hashlib.sha256(data).hexdigest() != result.patch:
                raise GateError("The verified patch changed during review")
            patch = redact(data[:200_000].decode("utf-8", errors="replace"))
            if len(data) > 200_000:
                patch += "\nPreview truncated. Inspect the complete local result patch.\n"
        report_path = files.root / "report.md"
        report = (_read(report_path, 2 * 1024 * 1024).decode("utf-8")
                  if _entry(report_path, directory=False, missing=True) is not None else progress.reason)
        verdict_path = files.root / "disposition.json"
        verdict = (files.read(verdict_path.name, Disposition)
                   if _entry(verdict_path, directory=False, missing=True) is not None else None)
        if verdict and (verdict.result, verdict.session) != (result, identifier):
            raise GateError("The recorded disposition identifies a different result")
        return progress, result, redact(report), patch, verdict, authorization.preview.settings.operator

    def decide(self, decision, digest):
        if digest != fingerprint(decision):
            raise GateError("Review the exact result disposition")
        progress, result, _, _, verdict, operator = self.inspect(decision.session)
        if (result != decision.result or operator != decision.reviewer or verdict
                or decision.decision == "accept" and progress.outcome != "SUCCESS"):
            raise GateError("Only a current verified result can receive this decision")
        files = SessionFiles(self.base, decision.session)
        with files.lock():
            _, _, current = files.reopen()
            if current != progress or files.read(progress.result, PublishedResult) != result:
                raise GateError("The session result changed during approval")
            target = files.root / "disposition.json"
            if _entry(target, directory=False, missing=True) is not None:
                raise GateError("A result decision has already been recorded")
            files.save(target.name, decision)
