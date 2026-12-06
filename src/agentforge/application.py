"""UI-independent commands for a repository's local runtime."""

import hashlib
import json
import os
import tomllib
from pathlib import Path
from typing import Annotated

from pydantic import Field

from .portable import Identifier, PortableModel, PortablePlan, ProjectConfig
from .readiness import next_task, progress, readiness
from .repository import _directory, _entry, inspect_repository
from .runtime import Commit, Conflict, Review, RuntimeError, RuntimeStore, View


class Proposal(PortableModel):
    id: Identifier
    base_revision: Annotated[int, Field(gt=0)]
    baseline_sha: Commit
    plan: PortablePlan

    def digest(self) -> str:
        return hashlib.sha256(self.to_json().encode("utf-8")).hexdigest()


def import_plan(path: Path) -> PortablePlan:
    return PortablePlan.from_json(path.read_text(encoding="utf-8"))


class ProjectRuntime:
    """Bind the project and its local database without creating it on read."""

    def __init__(self, path: Path):
        self.root = _directory(path)
        self.integration = self.root / ".agentforge"
        _entry(self.integration, directory=True)
        config = self.integration / "project.toml"
        _entry(config, directory=False)
        self.config = ProjectConfig.model_validate(tomllib.loads(config.read_text(encoding="utf-8")))
        self.directory = self.integration / "runtime"

    def _store(self, *, create: bool = False) -> RuntimeStore:
        db = self.directory / "runtime.sqlite"
        database_files = (db, *(db.with_name(db.name + suffix) for suffix in ("-journal", "-wal", "-shm")))
        if (self.root / self.config.plan).resolve() in database_files:
            raise RuntimeError("The configured portable plan overlaps the runtime database")
        directory = _entry(self.directory, directory=True, missing=True)
        if directory is None:
            if not create:
                raise RuntimeError("Runtime is not initialized. Run af runtime init --confirm")
            self.directory.mkdir()
        for path in database_files:
            entry = _entry(path, directory=False, missing=True)
            if entry is not None and entry.st_nlink != 1:
                raise RuntimeError(f"Runtime database paths cannot have hard links: {path}")
        if not create and not db.exists():
            raise RuntimeError("Runtime is not initialized. Run af runtime init --confirm")
        return RuntimeStore(db)

    def _head(self) -> str:
        report = inspect_repository(self.root)
        if report.error or not report.valid or report.head is None:
            raise RuntimeError(report.error or "A valid worktree with a committed HEAD is required")
        return report.head

    def initialize(self, *, confirmed: bool, plan: PortablePlan | None = None) -> View:
        if not confirmed:
            raise RuntimeError("Runtime initialization requires --confirm")
        head = self._head()
        if plan is None:
            path = self.root / self.config.plan
            _directory(path.parent)
            _entry(path, directory=False)
            plan = import_plan(path)
        return self._store(create=True).initialize(self.config.project_id, self.root, head, plan)

    def _bound_view(self, store: RuntimeStore) -> View:
        view = store.view()
        if view.project_id != self.config.project_id or Path(view.repository) != self.root:
            raise RuntimeError("Runtime belongs to a different project or repository")
        return view

    def view(self) -> View:
        return self._bound_view(self._store())

    def status(self) -> dict:
        view = self.view()
        return {
            "project_id": view.project_id,
            "baseline_sha": view.baseline_sha,
            "revision": view.plan.revision,
            "version": view.version,
            "verification": view.verification.model_dump() if view.verification is not None else None,
            "tasks": readiness(view),
            "milestones": progress(view),
        }

    def next(self) -> str | None:
        return next_task(self.view())

    def export(self, destination: Path | None = None) -> str:
        text = self.view().plan.to_json()
        if destination is not None:
            _directory(destination.parent)
            if os.name == "nt" and (
                destination.is_reserved() or ":" in destination.name or destination.name.endswith((" ", "."))
            ):
                raise RuntimeError("Invalid export filename")
            portable = self.root / self.config.plan
            if destination.resolve() == portable.resolve():
                raise RuntimeError("Export would target the configured portable plan")
            if destination.resolve().is_relative_to(self.directory):
                raise RuntimeError("Export cannot target the runtime database directory")
            with destination.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(text + "\n")
        return text

    @staticmethod
    def _preview(view: View, proposal: Proposal) -> dict:
        if proposal.base_revision != view.plan.revision or proposal.baseline_sha != view.baseline_sha:
            raise Conflict("Proposal base revision or baseline does not match the active snapshot")
        if proposal.plan.revision != view.plan.revision + 1:
            raise RuntimeError("New plan revision must be exactly one greater than the active revision")
        output = {
            "id": proposal.id, "digest": proposal.digest(), "base_revision": proposal.base_revision,
            "baseline_sha": proposal.baseline_sha, "revision": proposal.plan.revision,
            "plan": json.loads(proposal.plan.to_json()),
        }
        for field in ("tasks", "milestones"):
            before = {item.id: item for item in getattr(view.plan, field)}
            after = {item.id: item for item in getattr(proposal.plan, field)}
            output[field] = {
                "added": sorted(after.keys() - before.keys()),
                "removed": sorted(before.keys() - after.keys()),
                "changed": sorted(key for key in before.keys() & after.keys() if before[key] != after[key]),
            }
        return output

    def preview(self, proposal: Proposal) -> dict:
        view = self.view()
        if self._head() != view.baseline_sha:
            raise Conflict("Repository HEAD differs from the runtime baseline")
        return self._preview(view, proposal)

    def apply(self, proposal: Proposal, *, confirmed: bool, digest: str, decision: Review) -> View:
        if not confirmed:
            raise RuntimeError("Applying a proposal requires --confirm")
        proposal = Proposal.from_json(proposal.to_json())
        store = self._store()
        view = self._bound_view(store)
        preview = self._preview(view, proposal)
        if digest != preview["digest"]:
            raise Conflict("Proposal digest differs from the reviewed preview")
        if self._head() != view.baseline_sha:
            raise Conflict("Repository HEAD differs from the runtime baseline")
        # The event stores the decision and the identity of the confirmed proposal.
        return store.revise_plan(
            proposal.plan, base_revision=proposal.base_revision, baseline_sha=proposal.baseline_sha,
            decision=decision, expected=view.version, proposal_id=proposal.id, proposal_digest=digest,
        )
