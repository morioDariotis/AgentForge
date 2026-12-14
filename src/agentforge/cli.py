import argparse
import json
import shutil
import sys
import tomllib
from dataclasses import asdict
from pathlib import Path

from . import __version__
from .plan import load_plan, validate_plan
from .repository import initialize_repository, inspect_repository


def project_plan(repo: Path) -> Path:
    root = repo.resolve(strict=True)
    config = root / ".agentforge" / "project.toml"
    if not config.resolve().is_relative_to(root):
        raise ValueError("Config escapes repository")
    data = tomllib.loads(config.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1:
        raise ValueError("Unsupported project schema")
    path = (root / data["plan"]).resolve(strict=True)
    if not path.is_relative_to(root):
        raise ValueError("Plan escapes repository")
    return path


def configure_sessions(sub):
    packages = sub.add_parser("package", help="validate or seal a directory development package")
    commands = packages.add_subparsers(dest="package_command", required=True)
    commands.add_parser("validate").add_argument("path", type=Path)
    commands.add_parser("schema")
    seal = commands.add_parser("seal")
    seal.add_argument("path", type=Path)
    seal.add_argument("--source", required=True, type=Path)
    seal.add_argument("--id", required=True)
    seal.add_argument("--name", required=True)
    seal.add_argument("--version", default="1.0")
    run = sub.add_parser("run", help="review once and execute an autonomous local development session")
    run.add_argument("--repo", type=Path, dest="run_repo")
    run.add_argument("--package", type=Path, required=True)
    run.add_argument("--strategy", choices=("local-balanced",), default="local-balanced")
    run.add_argument("--max-hours", type=float, default=8)
    run.add_argument("--attempt-seconds", type=int, default=120)
    run.add_argument("--attempts", help="Comma-separated implementation attempt budget for each reviewed local model")
    run.add_argument("--infrastructure", default="stop",
                     choices=("stop", "retry-settled-once", "retry-provider", "retry-provider-and-pipe"),
                     help="Authorize bounded recovery for proven settled provider or pipe-close failures")
    run.add_argument("--unattended", action="store_true", help="run without questions after the exact session approval")
    run.add_argument("--preview-only", action="store_true")
    run.add_argument("--settings-state", type=Path)
    run.add_argument("--executor", choices=("opencode", "native"), default="opencode")
    run.add_argument("--native-image", help="Exact immutable local native coding image ID")
    run.add_argument("--state", type=Path)
    sessions = sub.add_parser("session", help="inspect, resume, cancel or read an existing approved session")
    sessions.add_argument("--state", type=Path)
    actions = sessions.add_subparsers(dest="session_command", required=True)
    for action in ("status", "resume", "cancel", "report"):
        actions.add_parser(action).add_argument("session")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(prog="af", description="AgentForge bootstrap and repository onboarding")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "doctor",
        help="report Python compatibility and executable paths found on PATH",
        description=(
            "Report Python compatibility and executable paths found on PATH. "
            "A null path means the tool was not found on PATH. "
            "Doctor does not launch tools or verify their versions, health, or authentication."
        ),
    )
    sub.add_parser("validate")
    plan_parser = sub.add_parser("plan")
    plan_parser.add_argument("--runtime", action="store_true", help="show the active SQLite plan and readiness")
    plan_commands = plan_parser.add_subparsers(dest="plan_command")
    plan_commands.add_parser("import").add_argument("file", type=Path)
    plan_commands.add_parser("export").add_argument("--out", type=Path)
    sub.add_parser("status", help="show runtime status and milestone progress")
    sub.add_parser("next", help="show the first eligible runtime task")
    gui = sub.add_parser("gui", help="open the AgentForge desktop application")
    gui.add_argument("--config", type=Path)
    runtime = sub.add_parser("runtime").add_subparsers(dest="runtime_command", required=True)
    runtime_init = runtime.add_parser("init")
    runtime_init.add_argument("--confirm", action="store_true")
    runtime_init.add_argument("--plan", type=Path)
    proposals = sub.add_parser("proposal").add_subparsers(dest="proposal_command", required=True)
    proposals.add_parser("preview").add_argument("file", type=Path)
    apply = proposals.add_parser("apply")
    apply.add_argument("file", type=Path)
    apply.add_argument("--confirm", action="store_true")
    apply.add_argument("--digest", required=True)
    apply.add_argument("--reviewer", required=True)
    apply.add_argument("--evidence", required=True)
    agents = sub.add_parser("agents", help="inspect and smoke-test agent adapters")
    agent_commands = agents.add_subparsers(dest="agent_command", required=True)
    agent_doctor = agent_commands.add_parser("doctor")
    agent_list = agent_commands.add_parser("list")
    agent_list.add_argument("--config", type=Path)
    agent_preflight = agent_commands.add_parser("preflight")
    agent_preflight.add_argument("--config", type=Path)
    agent_preflight.add_argument("--profile", required=True)
    for agent_probe in (agent_doctor, agent_preflight):
        agent_probe.add_argument("--ollama-endpoint", default="http://127.0.0.1:11434")
        agent_probe.add_argument("--allow-ollama", action="store_true")
        agent_probe.add_argument("--codex-home", type=Path)
    agent_smoke = agent_commands.add_parser("smoke")
    agent_smoke.add_argument("--provider", choices=("fake", "opencode", "codex"), required=True)
    agent_smoke.add_argument("--confirm", action="store_true")
    repo = sub.add_parser("repo", help="inspect or initialize a Git worktree")
    repo_sub = repo.add_subparsers(dest="repo_command", required=True)
    repo_sub.add_parser("inspect")
    repo_init = repo_sub.add_parser("init")
    repo_init.add_argument("--confirm", action="store_true")
    try:
        configure_sessions(sub)
        if "scheduler" in argv:
            from .scheduler_cli import configure_parser, run_scheduler

            configure_parser(sub)
        else:
            sub.add_parser("scheduler", help="schedule authorized local tasks (requires core extra)")
        args = parser.parse_args(argv)
        if args.command in ("package", "run", "session"):
            from .session_cli import run_sessions

            return run_sessions(args)
        if args.command == "scheduler":
            return run_scheduler(args)
        if args.command == "gui":
            try:
                from .desktop import launch
            except ModuleNotFoundError as exc:
                if exc.name not in ("PySide6", "pydantic", "pydantic_core"):
                    raise
                raise ValueError("Desktop requires uv sync --locked --extra core --extra gui") from exc
            return launch(args.repo, args.config)
        if args.command == "agents":
            try:
                from .agent_cli import run_agents
            except ModuleNotFoundError as exc:
                if exc.name not in ("pydantic", "pydantic_core"):
                    raise
                raise ValueError("Agent commands require the core extra. Install with uv sync --locked --extra core") from exc
            return run_agents(args)
        if args.command == "doctor":
            python_supported = sys.version_info >= (3, 12)
            executables = {
                name: shutil.which(name)
                for name in ("git", "uv", "opencode", "codex", "ollama", "gh")
            }
            report = {
                "version": __version__,
                "python": sys.version.split()[0],
                "python_supported": python_supported,
                "executables": executables,
                "mode": "BOOTSTRAP_READ_ONLY",
            }
            print(json.dumps(report, indent=2))
            return 0 if python_supported else 1
        if args.command == "repo":
            if args.repo_command == "inspect":
                inspection = inspect_repository(args.repo)
                print(json.dumps(asdict(inspection), indent=2))
                return 2 if inspection.error else 0
            result = initialize_repository(args.repo, confirmed=args.confirm)
            print(json.dumps({"result": result}))
            return 0
        if args.command in ("status", "next", "runtime", "proposal") or (
            args.command == "plan" and (args.runtime or args.plan_command)
        ):
            try:
                from .runtime_cli import run_runtime
            except ModuleNotFoundError as exc:
                if exc.name not in ("pydantic", "pydantic_core"):
                    raise
                raise ValueError("Runtime commands require the core extra. Install with uv sync --locked --extra core") from exc
            return run_runtime(args)
        plan = load_plan(project_plan(args.repo))
        order = validate_plan(plan)
        if args.command == "validate":
            print(f"VALID: {len(plan['milestones'])} milestones, {len(order)} tasks; no acceptance implied")
        else:
            tasks = {t["id"]: t for t in plan["tasks"]}
            for tid in order:
                task = tasks[tid]
                print(f"{tid}: {task['title']} [PLANNED; deps: {', '.join(task['depends_on']) or '-'}]")
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except ModuleNotFoundError as exc:
        if exc.name not in ("pydantic", "pydantic_core"):
            raise
        print("ERROR: This command requires uv sync --locked --extra core", file=sys.stderr)
        return 2
