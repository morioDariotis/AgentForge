"""CLI formatting for the optional local runtime application."""

import json
import sqlite3
from dataclasses import asdict

from .application import ProjectRuntime, Proposal, import_plan
from .readiness import readiness
from .runtime import Review


def _result(args):
    if args.command == "plan" and args.runtime and args.plan_command:
        raise ValueError("Use plan --runtime or a plan subcommand")
    if args.command == "plan" and args.plan_command == "import":
        plan = import_plan(args.file)
        return {"revision": plan.revision, "tasks": len(plan.tasks), "milestones": len(plan.milestones)}

    project = ProjectRuntime(args.repo)
    if args.command == "status":
        return project.status()
    if args.command == "next":
        return {"next": project.next()}
    if args.command == "runtime":
        plan = import_plan(args.plan) if args.plan is not None and args.confirm else None
        view = project.initialize(confirmed=args.confirm, plan=plan)
        return {"project_id": view.project_id, "revision": view.plan.revision, "version": view.version}
    if args.command == "proposal":
        proposal = Proposal.from_json(args.file.read_text(encoding="utf-8"))
        if args.proposal_command == "preview":
            return project.preview(proposal)
        decision = Review(reviewer=args.reviewer, reference=args.evidence)
        view = project.apply(proposal, confirmed=args.confirm, digest=args.digest, decision=decision)
        return {"revision": view.plan.revision, "version": view.version}
    if args.plan_command == "export":
        text = project.export(args.out)
        return json.loads(text) if args.out is None else {"exported": str(args.out)}
    view = project.view()
    return {"plan": json.loads(view.plan.to_json()), "readiness": readiness(view)}


def run_runtime(args) -> int:
    try:
        output = _result(args)
    except sqlite3.Error as exc:
        raise ValueError(f"Runtime database error: {exc}") from exc
    print(json.dumps(output, default=asdict, indent=2))
    return 0
