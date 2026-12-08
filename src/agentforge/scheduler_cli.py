"""Desktop and CLI construction of the trusted scheduler from local configuration."""

import json
from dataclasses import asdict, is_dataclass
from pathlib import Path

from pydantic import BaseModel

from .acceptance import ReviewTicket
from .application import ProjectRuntime
from .docker_backend import DockerBackend
from .gate_engine import EvidenceStore
from .gate_spec import GateError, TrustedModel
from .repository import _directory, _entry
from .runtime import Review
from .scheduler import Schedule, Scheduler
from .worktree import Worktrees


class SchedulerFiles(TrustedModel):
    schedule: Schedule
    workspace: str
    docker: str | None = None


def load_scheduler(repository: Path, configuration: Path) -> Scheduler:
    project = ProjectRuntime(repository)
    if configuration.absolute().is_relative_to(project.root):
        raise GateError("Scheduler approvals must be stored outside the candidate repository")
    _directory(configuration.parent)
    entry = _entry(configuration, directory=False)
    if entry.st_size > 1_048_576 or entry.st_nlink != 1:
        raise GateError("Scheduler configuration is not a bounded standalone file")
    files = SchedulerFiles.model_validate_json(configuration.read_bytes())
    workspace_path = Path(files.workspace)
    if not workspace_path.is_absolute():
        raise GateError("Scheduler control directory needs an absolute path")
    control = _directory(workspace_path)
    if control.is_relative_to(project.root) or project.root.is_relative_to(control):
        raise GateError("Scheduler control state must be separate from the repository")
    key_path = control / "evidence.key"
    info = _entry(key_path, directory=False)
    if info.st_size != 32 or info.st_nlink != 1:
        raise GateError("Expected an independently provisioned 32-byte evidence key")
    docker = Path(files.docker) if files.docker else None
    if docker is not None:
        if not docker.is_absolute() or docker.resolve(strict=True) != docker or docker.is_relative_to(project.root):
            raise GateError("Docker CLI must be canonical and outside the repository")
        _directory(docker.parent)
        _entry(docker, directory=False)
    store = project._store()
    project._bound_view(store)
    return Scheduler(
        runtime=store, worktrees=Worktrees(control / "worktrees", prepare=False),
        evidence=EvidenceStore(control / "evidence", key_path.read_bytes()), schedule=files.schedule,
        coding=DockerBackend(docker, _directory(control / "coding")) if docker else None,
        verifying=DockerBackend(docker, _directory(control / "verifying")) if docker else None,
    )


def configure_parser(sub) -> None:
    parser = sub.add_parser("scheduler", help="schedule authorized local tasks")
    parser.add_argument("--config", type=Path, required=True)
    commands = parser.add_subparsers(dest="scheduler_command", required=True)
    commands.add_parser("dry-run")
    commands.add_parser("preflight").add_argument("task")
    commands.add_parser("diagnostics").add_argument("run_id")
    ready = commands.add_parser("ready")
    ready.add_argument("task")
    prepare = commands.add_parser("prepare")
    prepare.add_argument("--mode", choices=("step", "supervised"), default="step")
    prepare.add_argument("--task")
    prepare.add_argument("--start")
    prepare.add_argument("--repair-reference")
    prepare.add_argument("--reviewer")
    run = commands.add_parser("execute")
    run.add_argument("run_id")
    run.add_argument("--digest", required=True)
    run.add_argument("--confirm", action="store_true")
    pause = commands.add_parser("pause")
    cancel = commands.add_parser("cancel")
    cancel.add_argument("run_id")
    for action in (pause, cancel):
        action.add_argument("--confirm", action="store_true")
    recover = commands.add_parser("recover")
    recover.add_argument("run_id")
    recover.add_argument("--snapshot")
    recover.add_argument("--upstream-stopped", action="store_true")
    resume = commands.add_parser("resume")
    resume.add_argument("run_id")
    resume.add_argument("--snapshot", required=True)
    verify = commands.add_parser("reverify")
    verify.add_argument("run_id")
    review = commands.add_parser("review")
    review.add_argument("run_id")
    accept = commands.add_parser("accept")
    accept.add_argument("run_id")
    accept.add_argument("--ticket", required=True)
    accept.add_argument("--version", required=True, type=int)
    for action in (ready, accept, recover, resume, verify):
        action.add_argument("--reviewer", required=True)
        action.add_argument("--reference", required=True)
        action.add_argument("--confirm", action="store_true")


def json_value(value):
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if is_dataclass(value):
        return asdict(value)
    raise TypeError(f"Unsupported scheduler output: {type(value).__name__}")


def run_scheduler(args) -> int:
    from .gate_spec import fingerprint

    scheduler = load_scheduler(args.repo, args.config)
    command = args.scheduler_command
    if command == "dry-run":
        output = scheduler.dry_run()
    elif command == "preflight":
        output = scheduler.preflight(args.task)
    elif command == "diagnostics":
        output = scheduler.diagnostics(args.run_id)
    elif command == "prepare":
        repair = Review(reviewer=args.reviewer, reference=args.repair_reference) if args.repair_reference else None
        record = scheduler.prepare(args.mode, task=args.task, start=args.start, repair=repair)
        output = {"preview": record, "approval_digest": fingerprint(record.approval) if record.approval else None}
    elif command == "review":
        output = scheduler.review(args.run_id)
    else:
        if not args.confirm:
            raise GateError("This scheduler action requires --confirm")
        if command == "execute":
            output = scheduler.run(args.run_id, digest=args.digest)
        elif command in ("pause", "cancel"):
            scheduler.control(command, getattr(args, "run_id", None))
            output = scheduler.dry_run()
        else:
            decision = Review(reviewer=args.reviewer, reference=args.reference)
            if command == "ready":
                scheduler.authorize_task(args.task, decision)
                output = scheduler.dry_run()
            elif command == "accept":
                ticket = ReviewTicket(version=args.version, digest=args.ticket)
                output = scheduler.review(args.run_id, ticket=ticket, decision=decision)
            elif command == "recover":
                output = scheduler.recover(args.run_id, decision, upstream_stopped=args.upstream_stopped,
                                           snapshot=args.snapshot)
            elif command == "resume":
                output = scheduler.resume(args.run_id, args.snapshot, decision)
            else:
                output = scheduler.reverify(args.run_id, decision)
    print(json.dumps(output, default=json_value, indent=2))
    return 0
