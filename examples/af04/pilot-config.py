"""Prepare local settings only after an independently approved AF05 decomposition."""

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
from agentforge.repository import _directory, _entry, _git
from agentforge.runtime import Review, gate_digest
from agentforge.scheduler import Schedule
from agentforge.scheduler_cli import SchedulerFiles

TASK = "AF05.01"
PATH = "src/agentforge/pilot_format.py"
TEST = "tests/test_af05_pilot_contract.py"
VERSIONS = {"pytest": "9.2.0", "ruff": "0.17.6"}
PROTECTED = (".agentforge", ".github", "AGENTS.md", "deploy", "docs", "gates", "pyproject.toml", "tests", "uv.lock")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("repo", "workspace", "docker"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("baseline", "operator", "reference", "coding-image", "verifier-image", "python-version"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--revision", type=int, required=True)
    args = parser.parse_args()
    if not IMAGE_ID.fullmatch(args.coding_image) or not IMAGE_ID.fullmatch(args.verifier_image):
        parser.error("Both images require exact approved local image IDs")
    project = ProjectRuntime(args.repo)
    view = project.view()
    if view.plan.revision != args.revision or args.revision <= 2 or view.baseline_sha != args.baseline:
        parser.error("AF05 requires a separately approved current plan revision and baseline")
    if project._head() != view.baseline_sha:
        parser.error("Repository HEAD differs from the accepted runtime baseline")
    task = view.task(TASK)
    if (task.scope != [PATH] or task.depends_on != ["AF04.05"] or not view.is_accepted("AF04.05")
            or {(gate.id, gate.type, gate.required) for gate in task.gates}
            != {("pytest", "command", True), ("ruff", "command", True)}):
        parser.error("The task or its accepted dependency binding differs from the approved proposal")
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
    _entry(docker, directory=False)
    decision = Review(reviewer=args.operator, reference=args.reference)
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
