import argparse
import json
from pathlib import Path
import shutil
import sys
import tomllib

from . import __version__
from .plan import load_plan, validate_plan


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
    parser = argparse.ArgumentParser(prog="af", description="AgentForge bootstrap (read-only)")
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
