"""Local project index, typed plan drafting, and explicit gate configuration."""

import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

from .agent_profiles import Chain, ProfileEntry, Profiles
from .agents import CapabilityApproval, CapabilityGrant
from .application import ProjectRuntime, Proposal
from .docker_backend import IMAGE_ID, DockerBackend
from .gate_spec import (
    CommandGate,
    ExecutionPolicy,
    FileGate,
    GateError,
    IsolatedInvocation,
    file_digest,
    relative_path,
)
from .laboratory import ENDPOINT
from .portable import GateSpec, Milestone, PortablePlan, Task
from .repository import _directory, _entry, initialize_repository, inspect_repository
from .runtime import gate_digest
from .scheduler import Schedule
from .scheduler_cli import SchedulerFiles, load_scheduler
from .worktree import Change, Worktrees


class ProjectLibrary:
    def __init__(self, directory: Path):
        self.directory = directory

    def entries(self):
        if not self.directory.exists():
            return []
        folder = _directory(self.directory)
        entries = []
        for path in sorted(folder.glob("*.json"), key=lambda item: item.lstat().st_mtime_ns, reverse=True):
            info = _entry(path, directory=False)
            if info.st_nlink == 1 and info.st_size <= 8192:
                row = json.loads(path.read_bytes())
                if isinstance(row, dict) and isinstance(row.get("repo"), str):
                    entries.append(row)
        return entries

    def remember(self, repo: Path, config: Path | None):
        report = inspect_repository(repo)
        if not report.valid or report.error or report.git_root is None:
            raise GateError(report.error or "Select a supported repository root")
        root = _directory(Path(report.git_root))
        if config is not None:
            _directory(config.parent)
            _entry(config, directory=False)
            if config.is_relative_to(root):
                raise GateError("Scheduler configuration must be outside the repository")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        identity = hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest()
        row = {"repo": str(root), "config": str(config) if config else None}
        DockerBackend._store(_directory(self.directory) / (identity + ".json"), row)
        return self.entries()


def draft(project: ProjectRuntime, item: Task | Milestone, *, expected: int | None = None) -> Proposal:
    view = project.view()
    if expected is not None and view.version != expected:
        raise GateError("The project changed while validating the form. Review the current plan.")
    document = json.loads(view.plan.to_json())
    group = "tasks" if isinstance(item, Task) else "milestones"
    document[group] = [row for row in document[group] if row["id"] != item.id]
    document[group].append(item.model_dump(mode="json"))
    document["revision"] += 1
    plan = PortablePlan.from_json(json.dumps(document))
    return Proposal(id="manual-" + uuid4().hex, base_revision=view.plan.revision,
                    baseline_sha=view.baseline_sha, plan=plan)


def gate_declarations(style):
    if style == "File digest":
        return [GateSpec(id="file", type="file")]
    if style in ("Ruff", "Pytest and Ruff"):
        tools = ("pytest", "ruff") if style == "Pytest and Ruff" else ("ruff",)
        return [GateSpec(id=tool, type="command", argv=[tool]) for tool in tools]
    raise GateError("Only a file digest or pinned isolated pytest/Ruff gates are supported")


def disposable(parent: Path, *, name=None, starting_path="note.txt", starting_bytes=b"before\n", registry=None) -> Path:
    folder = _directory(parent) / (name or ("AgentForge-lab-" + uuid4().hex[:8]))
    if folder.parent != parent or not folder.name.startswith("AgentForge-lab-"):
        raise GateError("Invalid disposable repository identity")
    relative_path(starting_path)
    Worktrees._scope((Change("A", starting_path),), (starting_path,), ("tests", ".gitignore"))
    folder.mkdir()
    registry = registry or parent / (folder.name + "-setup")
    registry.mkdir()
    manager = Worktrees(registry)
    manager._git(folder, "init", "-b", "lab")
    (folder / "AGENTS.md").write_bytes(b"# Disposable laboratory\n")
    starting = folder / starting_path
    starting.parent.mkdir(parents=True, exist_ok=True)
    with starting.open("xb") as file:
        file.write(starting_bytes)
    (folder / ".gitignore").write_bytes(b".agentforge/runtime/\n")
    manager._git(folder, "add", "--", "AGENTS.md", starting_path, ".gitignore")
    manager._git(folder, "commit", "-m", "Start disposable laboratory")
    initialize_repository(folder, confirmed=True)
    manager._git(folder, "add", "--", ".agentforge", ".gitignore")
    manager._git(folder, "commit", "-m", "Connect disposable laboratory")
    ProjectRuntime(folder).initialize(confirmed=True)
    return folder


def configure(project, task_id, values, decision, destination: Path, *, expected=None, capability_decision=None):
    """Write a separate, approved scheduler config without authorizing a task launch."""
    from .acceptance import GateApproval

    view = project.view()
    if expected is not None and (view.plan.revision, view.baseline_sha) != expected:
        raise GateError("The plan or baseline changed after configuration review")
    task = view.task(task_id)
    if not task.gates or not any(gate.required for gate in task.gates):
        raise GateError("Select an authored task with required gates")
    destination = destination.absolute()
    folder = _directory(destination.parent)
    if folder.is_relative_to(project.root) or project.root.is_relative_to(folder):
        raise GateError("Use a separate control directory outside the selected repository")
    executable = Path(values["docker"]).resolve(strict=True)
    _directory(executable.parent)
    _entry(executable, directory=False)
    if executable.is_relative_to(project.root) or not IMAGE_ID.fullmatch(values["coding"]):
        raise GateError("Require a canonical external Docker CLI and pinned coding image ID")
    paths = tuple(task.scope)
    for path in paths:
        relative_path(path)
    definitions, invocations = [], []
    command_inputs = tuple(part.strip() for part in values.get("inputs", "").split(",") if part.strip())
    nodes = tuple(part.strip() for part in values.get("tests", "").split(",") if part.strip())
    tests = tuple(sorted({node.partition("::")[0] for node in nodes}))
    docker_digest = file_digest(executable)
    protected = ("tests",)
    Worktrees._scope(tuple(Change("M", path) for path in paths), paths, protected)
    for gate in task.gates:
        common = {"id": gate.id, "declaration_digest": gate_digest(gate), "required": gate.required,
                  "timeout": 30, "max_output": 16_384}
        if gate.type == "file" and gate.id == "file":
            path = values["file"]
            if path not in paths:
                raise GateError("File gate target must match an exact approved write path")
            definitions.append(FileGate(**common, path=path, predicate="sha256",
                                        sha256=values["hash"], max_bytes=131_072))
        elif gate.type == "command" and gate.id in ("pytest", "ruff") and gate.argv == [gate.id]:
            if not IMAGE_ID.fullmatch(values.get("verifier", "")):
                raise GateError("An approved pinned verifier image is required")
            if gate.id == "pytest" and (not tests or any(not name.startswith("tests/") for name in tests)):
                raise GateError("Provide exact protected tests/ node IDs using the reviewed subprocess contract")
            is_test = gate.id == "pytest"
            invocation = IsolatedInvocation(
                image=values["verifier"], docker_digest=docker_digest, python=values["python"],
                tool=gate.id, tool_version=values[gate.id],
                inputs=tuple(dict.fromkeys((*command_inputs, *tests))) if is_test else command_inputs,
                targets=tests if is_test else command_inputs, trusted_tests=tests if is_test else (),
                required_tests=nodes if is_test else (),
            )
            invocations.append(invocation)
            definitions.append(CommandGate(**common, invocation=invocation))
        else:
            raise GateError("Gate is unsupported by the isolated local worker; execution remains blocked")
    approval = GateApproval(
        project_id=view.project_id, subject="task", identifier=task_id, revision=view.plan.revision,
        baseline_sha=view.baseline_sha, gates=tuple(definitions), scope=paths, protected=protected, decision=decision,
        policy=ExecutionPolicy(commands=tuple(invocations), max_timeout=30, max_output=16_384),
    )
    existing = {path for path in paths if (project.root / path).is_file()}
    existing.update(part.strip() for part in values.get("reads", "").split(",") if part.strip())
    for path in existing:
        relative_path(path)
    Worktrees._scope(tuple(Change("M", path) for path in existing), None, protected)
    requested = (
        *(CapabilityGrant(capability="repository_read", scope=path) for path in sorted(existing)),
        *(CapabilityGrant(capability="repository_write", scope=path) for path in paths),
        CapabilityGrant(capability="shell_network", scope=ENDPOINT),
    )
    chain = tuple(model.strip() for model in values["models"].split(",") if model.strip())
    if not chain or len(chain) > 4 or len(set(chain)) != len(chain):
        raise GateError("Select one to four distinct installed model names in chain order")
    profiles = {
        f"local-{index}": ProfileEntry(
            provider="opencode", model="ollama/" + model, max_attempts=2 if index == 1 else 1,
            requested=requested, approvals=tuple(CapabilityApproval(grant=grant,
                decision_ref=(capability_decision or decision).reference)
                                                 for grant in requested),
        ) for index, model in enumerate(chain, 1)
    }
    if destination.exists():
        service = load_scheduler(project.root, destination)
        with service._lease() as journal:
            if project.view().version != view.version:
                raise GateError("Runtime changed during configuration review")
            active = service._read(journal / "current.json")
            if (view.verification is not None or any(
                row.state in ("RUNNING", "VERIFYING", "REVIEW_REQUIRED") for row in view.tasks.values()
            ) or active and active.stage != "stopped"):
                raise GateError("Settle the active attempt and independent review before editing configuration")
            current = SchedulerFiles.model_validate_json(destination.read_bytes())
            if (Path(current.workspace) != service.evidence.directory.parent or
                    current.docker != str(executable) or current.schedule.coding_image != values["coding"] or
                    any(g.project_id != view.project_id or g.baseline_sha != view.baseline_sha
                        for g in current.schedule.gates.values())):
                raise GateError("Use the existing project workspace, Docker executable and coding image")
            schedule = current.schedule
            previous = schedule.gates.get(task_id)
            if previous is not None and previous.revision == view.plan.revision and view.is_accepted(task_id):
                raise GateError("The accepted task configuration is retained for this plan revision")
            scoped = Profiles(profiles=profiles, chains={schedule.chain: Chain(profiles=tuple(profiles))})
            previous_profiles = schedule.task_profiles
            if not previous_profiles and len(schedule.gates) == 1:
                previous_profiles = {next(iter(schedule.gates)): schedule.profiles}
            saved = schedule.model_copy(update={
                "gates": {**schedule.gates, task_id: approval},
                "task_profiles": {**previous_profiles, task_id: scoped},
            })
            DockerBackend._store(destination, current.model_copy(update={"schedule": saved}).model_dump(mode="json"))
        return destination
    workspace = folder / ("control-" + uuid4().hex[:12])
    scoped = Profiles(profiles=profiles, chains={"local": Chain(profiles=tuple(profiles))})
    files = SchedulerFiles(
        workspace=str(workspace), docker=str(executable),
        schedule=Schedule(coding_image=values["coding"], gates={task_id: approval}, chain="local",
            profiles=scoped, task_profiles={task_id: scoped}),
    )
    workspace.mkdir(mode=0o700)
    for label in ("worktrees", "evidence", "coding", "verifying"):
        (workspace / label).mkdir(mode=0o700)
    with (workspace / "evidence.key").open("xb") as file:
        file.write(os.urandom(32))
    with destination.open("x", encoding="utf-8") as file:
        file.write(files.model_dump_json(indent=2) + "\n")
    return destination
