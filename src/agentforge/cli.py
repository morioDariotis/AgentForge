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


def main(argv=None):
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
    sub.add_parser("plan")
    repo = sub.add_parser("repo", help="inspect or initialize a Git worktree")
    repo_sub = repo.add_subparsers(dest="repo_command", required=True)
    repo_sub.add_parser("inspect")
    repo_init = repo_sub.add_parser("init")
    repo_init.add_argument("--confirm", action="store_true")
    try:
        args = parser.parse_args(argv)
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
