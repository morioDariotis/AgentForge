"""Prepare local settings for a separately authorized AF04 pilot fixture."""

import argparse
import secrets
from pathlib import Path

from agentforge.acceptance import GateApproval
from agentforge.agent_profiles import Chain, ProfileEntry, Profiles
from agentforge.agents import CapabilityApproval, CapabilityGrant
from agentforge.application import ProjectRuntime
from agentforge.docker_backend import IMAGE_ID
from agentforge.gate_spec import (
    CommandGate,
    ExecutionPolicy,
    IsolatedInvocation,
    file_digest,
)
from agentforge.portable import PortablePlan
from agentforge.repository import _directory, _entry, _git, inspect_repository
from agentforge.runtime import Review, gate_digest
from agentforge.scheduler import Schedule
from agentforge.scheduler_cli import SchedulerFiles

TASK = "AF05.01"
PATH = "src/agentforge/pilot_format.py"
TEST = "tests/test_af05_pilot_contract.py"
ACCEPTED_PARENT = "894e26e621ef736bed820c1d46e1acc37f660032"
VERSIONS = {"pytest": "9.2.0", "ruff": "0.17.6"}
PROTECTED = (".agentforge", ".github", "AGENTS.md", "deploy", "docs", "gates", "pyproject.toml", "tests", "uv.lock")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("repo", "workspace", "docker"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("baseline", "operator", "reference", "coding-image", "verifier-image", "python-version"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--runner-sha", required=True)
    parser.add_argument("--initialize", action="store_true")
    args = parser.parse_args()
    if not IMAGE_ID.fullmatch(args.coding_image) or not IMAGE_ID.fullmatch(args.verifier_image):
        parser.error("Both images require exact approved local image IDs")
    project = ProjectRuntime(args.repo)
    runner = Path(__file__).resolve().parents[2]
    if (runner.is_relative_to(project.root) or project.root.is_relative_to(runner)
            or _git(runner, "rev-parse", "HEAD").stdout.decode().strip() != args.runner_sha
            or _git(runner, "status", "--porcelain").stdout):
        parser.error("Use a separate, clean runner checkout at the independently authorized SHA")
    pilot = PortablePlan.from_json(Path(__file__).with_name("pilot-plan.json").read_text(encoding="utf-8"))
    observed = inspect_repository(project.root)
    if not observed.valid or observed.error or observed.dirty or observed.head != args.baseline:
        parser.error("The target repository must be clean at the exact reviewed pilot baseline")
    parents = _git(project.root, "rev-list", "--parents", "-n", "1", args.baseline).stdout.decode().split()
    changes = _git(project.root, "diff", "--name-status", ACCEPTED_PARENT, args.baseline).stdout.decode().splitlines()
    if parents != [args.baseline, ACCEPTED_PARENT] or set(changes) != {f"A\t{PATH}", f"A\t{TEST}"}:
        parser.error("Pilot baseline must add only the two reviewed fixture files to the accepted master")
    for path, template in ((TEST, "test_af05_pilot_contract.py.example"), (PATH, "pilot_format_stub.py.example")):
        reference = Path(__file__).with_name(template).read_bytes()
        fixture = _git(project.root, "show", f"{args.baseline}:{path}").stdout
        if reference.replace(b"\r\n", b"\n") != fixture:
            parser.error(f"The baseline does not contain the exact independently reviewed {path}")
    docker = args.docker.resolve(strict=True)
    control = args.workspace.absolute()
    _directory(control.parent)
    if control.is_relative_to(project.root) or project.root.is_relative_to(control):
        parser.error("Control and keys must be outside the target repository")
    if _entry(control, directory=True, missing=True) is not None:
        parser.error("Pilot control directory already exists")
    _entry(docker, directory=False)
    decision = Review(reviewer=args.operator, reference=args.reference)
    view = project.initialize(confirmed=True, plan=pilot) if args.initialize else project.view()
    if view.plan.to_json() != pilot.to_json() or view.baseline_sha != args.baseline:
        parser.error("Use the exact isolated pilot runtime plan and reviewed target baseline")
    task = view.task(TASK)
    definitions = []
    invocations = []
    digest = file_digest(docker)
    for declaration in task.gates:
        tool = declaration.id
        is_test = tool == "pytest"
        invocation = IsolatedInvocation(
            image=args.verifier_image, docker_digest=digest, python=args.python_version,
            tool=tool, tool_version=VERSIONS[tool], inputs=(PATH, TEST) if is_test else (PATH,),
            targets=(TEST,) if is_test else (PATH,), trusted_tests=(TEST,) if is_test else (),
            required_tests=(TEST + "::test_status_format_from_candidate",) if is_test else (),
        )
        invocations.append(invocation)
        definitions.append(CommandGate(id=tool, declaration_digest=gate_digest(declaration), required=True,
                                       timeout=30, max_output=16_384, invocation=invocation))
    approval = GateApproval(
        project_id=view.project_id, subject="task", identifier=task.id, revision=view.plan.revision,
        baseline_sha=view.baseline_sha, scope=(PATH,), protected=PROTECTED, gates=tuple(definitions),
        policy=ExecutionPolicy(commands=tuple(invocations), max_timeout=30, max_output=16_384), decision=decision,
    )
    grants = (CapabilityGrant(capability="repository_read", scope=PATH),
              CapabilityGrant(capability="repository_write", scope=PATH),
              CapabilityGrant(capability="shell_network", scope="http://127.0.0.1:11434"))
    approvals = tuple(CapabilityApproval(grant=grant, decision_ref=args.reference) for grant in grants)
    profiles = {
        name: ProfileEntry(
            provider="opencode", model=model, max_attempts=attempts, timeout_seconds=300,
            requested=grants, approvals=approvals,
        ) for name, model, attempts in (
            ("local_fast", "ollama/qwen3.5:9b", 2), ("local_strong", "ollama/qwen3.6:35b", 1),
        )
    }
    files = SchedulerFiles(
        workspace=str(control), docker=str(docker), schedule=Schedule(
            coding_image=args.coding_image, chain="default", gates={TASK: approval},
            profiles=Profiles(profiles=profiles, chains={"default": Chain(profiles=("local_fast", "local_strong"))}),
        ),
    )
    control.mkdir(mode=0o700)
    for name in ("worktrees", "evidence", "coding", "verifying"):
        (control / name).mkdir(mode=0o700)
    key = control / "evidence.key"
    with key.open("xb") as stream:
        stream.write(secrets.token_bytes(32))
    key.chmod(0o600)
    with (control / "scheduler.json").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(files.model_dump_json(indent=2) + "\n")
    print(control / "scheduler.json")


if __name__ == "__main__":
    main()
