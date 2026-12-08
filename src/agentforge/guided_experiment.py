"""Prepare a single scoped text-file experiment through the existing trusted services."""

import hashlib
import json
import re
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field

from .application import ProjectRuntime, Proposal
from .diagnostics import safe_text
from .gate_engine import redact
from .gate_spec import GateError, TrustedModel, fingerprint, relative_path
from .local_approval import Digest, RunId
from .portable import Milestone, PortablePlan, Task
from .project_workspace import configure, disposable, gate_declarations
from .repository import _directory
from .runtime import Review
from .scheduler_cli import load_scheduler
from .workspace_settings import DesktopSettings
from .worktree import Change, Worktrees

TASK = "LAB.01"


class Experiment(TrustedModel):
    id: RunId = Field(default_factory=lambda: uuid4().hex)
    name: Annotated[str, Field(min_length=1, max_length=120)]
    objective: Annotated[str, Field(min_length=1, max_length=768)]
    path: Annotated[str, Field(min_length=1, max_length=120)] = "note.txt"
    starting: Annotated[str, Field(max_length=8192)] = "before"
    expected: Annotated[str, Field(max_length=8192)] = "after"
    newline: Literal["LF", "CRLF", "None"] = "LF"
    encoding: Literal["UTF-8", "UTF-8 with BOM"] = "UTF-8"
    environment: Digest

    def content(self, value):
        lines = value.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
        if self.newline != "None":
            lines += "\n"
            if self.newline == "CRLF":
                lines = lines.replace("\n", "\r\n")
        return lines.encode("utf-8-sig" if self.encoding == "UTF-8 with BOM" else "utf-8")

    def validate_task(self):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*(?:/[a-zA-Z0-9][a-zA-Z0-9_.-]*)*", self.path):
            raise GateError("Enter one project-relative text file path, such as note.txt.")
        relative_path(self.path)
        Worktrees._scope((Change("M", self.path),), (self.path,), ("tests", ".gitignore"))
        if (safe_text(self.name, 120) != self.name or not self.objective.strip()
                or any(not line.isprintable() for line in self.objective.splitlines() if line)):
            raise GateError("Enter a printable experiment name and a clear objective.")
        if any(redact(value) != value for value in (self.objective, self.starting, self.expected)):
            raise GateError("Remove credentials from the task and fixture contents before review.")
        if self.content(self.starting) == self.content(self.expected):
            raise GateError("The expected bytes must differ from the starting bytes.")
        if len(json.dumps(self.expected, ensure_ascii=False).encode("utf-8")) > 8192:
            raise GateError("Shorten the expected text so it fits the bounded worker context.")

    @property
    def expected_digest(self):
        return hashlib.sha256(self.content(self.expected)).hexdigest()

    def task(self):
        text = self.content(self.expected).decode("utf-8-sig" if self.encoding == "UTF-8 with BOM" else "utf-8")
        requirement = (f"Write this exact text to {self.path} (JSON string escapes): "
                       f"{json.dumps(text, ensure_ascii=False)}. Byte encoding: {self.encoding}.")
        return Task(id=TASK, milestone="LAB", title=self.name, spec="AGENTS.md", objective=self.objective,
                    scope=[self.path], depends_on=[], acceptance=[requirement],
                    gates=gate_declarations("File digest"))

    def locations(self, settings):
        name = "AgentForge-lab-" + self.id[:16]
        root = Path(settings.projects) / name
        config = Path(settings.controls) / name / "scheduler.json"
        return root, config


class ExperimentDecisions(TrustedModel):
    plan: Review
    gates: Review
    capabilities: Review
    task: Review

    @classmethod
    def for_environment(cls, settings):
        return cls(**{name: settings.decision(name) for name in ("plan", "gates", "capabilities", "task")})


def setup_experiment(spec: Experiment, settings: DesktopSettings, digest: str, decisions: ExperimentDecisions):
    spec.validate_task()
    if spec.environment != fingerprint(settings) or digest != fingerprint(spec):
        raise GateError("Experiment or environment changed since review. Review the current setup.")
    if (len({item.reference for item in (decisions.plan, decisions.gates, decisions.capabilities, decisions.task)}) != 4
            or any(item.reviewer != settings.operator
                   for item in (decisions.plan, decisions.gates, decisions.capabilities, decisions.task))):
        raise GateError("Experiment setup requires distinct recorded approvals.")
    settings.validate_paths()
    settings.check_tools()
    root, config = spec.locations(settings)
    try:
        config.parent.mkdir(mode=0o700)
        _directory(config.parent)
        disposable(root.parent, name=root.name, starting_path=spec.path, starting_bytes=spec.content(spec.starting),
                   registry=config.parent / "repository-setup")
        project = ProjectRuntime(root)
        view = project.view()
        document = view.plan.model_dump(mode="json")
        document["milestones"].append(Milestone(id="LAB", title=spec.name).model_dump(mode="json"))
        document["tasks"].append(spec.task().model_dump(mode="json"))
        document["revision"] += 1
        proposal = Proposal(id="experiment-" + spec.id, base_revision=view.plan.revision, baseline_sha=view.baseline_sha,
                            plan=PortablePlan.model_validate(document))
        view = project.apply(proposal, confirmed=True, digest=project.preview(proposal)["digest"], decision=decisions.plan)
        configure(project, TASK, {"docker": settings.docker.path, "coding": settings.coding.id,
                                  "file": spec.path, "hash": spec.expected_digest, "models": ",".join(settings.chain)},
                  decisions.gates, config, expected=(view.plan.revision, view.baseline_sha),
                  capability_decision=decisions.capabilities)
        load_scheduler(root, config).authorize_task(TASK, decisions.task)
        return root, config
    except (ValueError, OSError) as exc:
        raise GateError(
            f"Setup stopped: {exc}\nRepository: {root}\nConfiguration: {config}\n"
            "Completed setup stages are retained. For an initialized project, reopen it in Projects and continue "
            "from the Plan or configuration form. For a partially created repository, leave it in place and use "
            "New experiment to start in a fresh directory."
        ) from exc
