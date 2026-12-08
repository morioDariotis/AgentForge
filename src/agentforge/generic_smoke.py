"""Second synthetic desktop fixture, using the generic AF03 Adapter interface."""

import argparse
import hashlib
import json
import secrets
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from uuid import uuid4

from . import runtime
from .acceptance import AcceptanceService, GateApproval
from .agents import (
    AgentProfile,
    AgentRequest,
    CapabilityApproval,
    CapabilityGrant,
    Limits,
)
from .docker_adapter import DockerAdapter, HandoffApproval
from .docker_backend import DockerBackend
from .gate_engine import EvidenceStore, GateEngine, LocalExecutor
from .gate_spec import ExecutionPolicy, FileGate, TrustedModel, fingerprint
from .portable import GateSpec, PortablePlan, Task
from .prompt_builder import PromptBinding, build_prompt
from .worktree import Worktrees

EXPECTED = {"work/note.txt": b"revised\n", "work/added.txt": b"added\n"}
INITIAL = {"work/note.txt": b"initial\n", "work/obsolete.txt": b"obsolete\n", "AGENTS.md": b"protected\n"}
WRITES = tuple(sorted(set(EXPECTED) | {"work/obsolete.txt"}))


class Fixture(TrustedModel):
    request: AgentRequest
    gate_approval: GateApproval
    prompt: str
    approval: HandoffApproval


def build_fixture(
    root: Path, model: str, endpoint: str, *, preserve: bool = False,
) -> tuple[AcceptanceService, GateApproval, AgentRequest, bytes]:
    root.mkdir()
    source = root / "source"
    source.mkdir()
    (source / "work").mkdir()
    (root / "trees").mkdir()
    (root / "logs").mkdir()
    for path, data in INITIAL.items():
        (source / path).write_bytes(data)
    worktrees = Worktrees(root / "trees")
    worktrees._git(source, "init", "-b", "fixture")
    worktrees._git(source, "add", "--", ".")
    worktrees._git(source, "commit", "-m", "Nonempty fixture")
    baseline = worktrees._git(source, "rev-parse", "HEAD").stdout.decode().strip()
    owned = worktrees.create(source, baseline)
    writes = tuple(sorted(EXPECTED)) if preserve else WRITES
    expected = dict(EXPECTED)
    if preserve:
        expected.update({path: INITIAL[path] for path in ("work/obsolete.txt", "AGENTS.md")})
    targets = {"work/note.txt": "note", "work/added.txt": "addition",
               "work/obsolete.txt": "preservation" if preserve else "deletion"}
    if preserve:
        targets["AGENTS.md"] = "protected"
    declarations = {path: GateSpec(id=name, type="file") for path, name in targets.items()}
    task = Task(
        id="manipulate", milestone="fixture", title="Update notes", spec="synthetic", depends_on=[],
        objective="Write revised followed by LF to work/note.txt. Create work/added.txt containing added followed by LF. "
                  + ("Preserve work/obsolete.txt byte for byte. " if preserve else "Delete work/obsolete.txt. ")
                  + "Use the permitted edit tools and preserve all other files.",
        scope=list(writes), acceptance=["All independently declared file predicates pass."],
        gates=list(declarations.values()),
    )
    plan = PortablePlan.model_validate({
        "schema_version": 1, "revision": 1, "milestones": [{"id": "fixture"}], "tasks": [task.model_dump()],
    })
    store = runtime.RuntimeStore(root / "runtime.sqlite")
    store.initialize("nonempty", source, baseline, plan)
    reviewer = runtime.Review(reviewer="Synthetic operator", reference="generic-fixture:scope")
    store.approve(task.id, reviewer, expected=store.view().version)
    store.ready(task.id, expected=store.view().version)
    store.start(task.id, "first", expected=store.view().version)
    version = store.view().version
    gates = GateApproval(
        project_id="nonempty", subject="task", identifier=task.id, revision=1, baseline_sha=baseline,
        scope=writes, policy=ExecutionPolicy(max_timeout=2, max_output=1024), decision=reviewer,
        gates=tuple(
            FileGate(id=declaration.id, declaration_digest=runtime.gate_digest(declaration), required=True,
                     timeout=2, max_output=1024, max_bytes=1024, path=path,
                     predicate="sha256" if path in expected else "absent",
                     sha256=hashlib.sha256(expected[path]).hexdigest() if path in expected else None)
            for path, declaration in declarations.items()
        ),
    )
    grants = (
        *(CapabilityGrant(capability="repository_read", scope=path) for path in ("work/note.txt", "work/obsolete.txt")),
        *(CapabilityGrant(capability="repository_write", scope=path) for path in writes),
        CapabilityGrant(capability="shell_network", scope=endpoint),
    )
    profile = AgentProfile(
        id="desktop", provider="opencode", model=f"ollama/{model}",
        limits=Limits(timeout=300, output_bytes=65_536, context_bytes=8192), requested=grants,
        approvals=tuple(CapabilityApproval(grant=grant, decision_ref=reviewer.reference) for grant in grants),
    )
    candidate = runtime.Candidate(sha=baseline, baseline_sha=baseline, plan_revision=1)
    prompt = build_prompt("initial", task, PromptBinding(
        project_id="nonempty", attempt_version=version, candidate=candidate, write_scope=writes, remaining_attempts=1,
    ), limit=profile.limits.context_bytes)
    request = AgentRequest(
        project_id="nonempty", task_id=task.id, attempt_version=version, candidate=candidate, owned=owned,
        scope=writes, profile=profile, context_digest=prompt.digest,
    )
    key = secrets.token_bytes(32)
    with (root / "evidence.key").open("xb") as stream:
        stream.write(key)
    engine = GateEngine(EvidenceStore(root / "logs", key), LocalExecutor())
    return AcceptanceService(store, worktrees, owned, engine), gates, request, prompt.prompt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("Preflight", "Prepare", "Execute", "Recover"))
    parser.add_argument("--docker", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--image", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--endpoint", default="http://127.0.0.1:11434")
    parser.add_argument("--fixture-id", default="")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--approval", default="")
    args = parser.parse_args(argv)
    args.state.mkdir(parents=True, exist_ok=True)
    backend = DockerBackend(args.docker, args.state)
    try:
        if args.action == "Preflight":
            ready = backend.discover() and backend.supports_workspace_bundle(args.image)
            print(json.dumps({"engine_and_bundle_image": ready, "inference": "not invoked"}))
            return 0 if ready else 3
        if args.action == "Recover":
            ready = backend.recover_workspace(args.run_id)
            print(json.dumps({"reconciled": ready}))
            return 0 if ready else 3
        if args.action == "Prepare":
            if not args.model:
                raise ValueError("Select the exact local model")
            fixture_id = uuid4().hex
            fixtures = args.state / "generic-fixtures"
            fixtures.mkdir(exist_ok=True)
            root = fixtures / fixture_id
            service, gates, request, prompt = build_fixture(root, args.model, args.endpoint, preserve=True)
            approval = DockerAdapter(backend, service, gates).preview(
                request, prompt, args.image, datetime.now(UTC) + timedelta(minutes=30),
            )
            fixture = Fixture(request=request, gate_approval=gates, prompt=prompt.decode(), approval=approval)
            (root / "preview.json").write_text(fixture.model_dump_json(), encoding="utf-8")
            print(json.dumps({"fixture_id": fixture_id, "digest": fingerprint(approval),
                              "preview": fixture.model_dump(mode="json")}, indent=2))
            return 0
        backend._name(args.fixture_id)
        root = args.state / "generic-fixtures" / args.fixture_id
        fixture = Fixture.model_validate_json((root / "preview.json").read_bytes())
        store = runtime.RuntimeStore(root / "runtime.sqlite")
        engine = GateEngine(EvidenceStore(root / "logs", (root / "evidence.key").read_bytes()), LocalExecutor())
        service = AcceptanceService(store, Worktrees(root / "trees"), fixture.request.owned, engine)
        events = []
        result = DockerAdapter(backend, service, fixture.gate_approval, fixture.approval, args.approval).run(
            fixture.request, fixture.prompt.encode(), events.append, Event(),
        )
        task = store.view().tasks[fixture.request.task_id]
        gates = {key: value.outcome for key, value in task.gates.items()}
        print(json.dumps({"run_id": fixture.approval.run_id, "result": result.model_dump(mode="json"),
                          "gates": gates, "receipts": {key: value.reference for key, value in task.gates.items()},
                          "events": [item.model_dump(mode="json") for item in events]}, indent=2))
        passed = (result.outcome == "EXITED" and len(gates) == len(fixture.gate_approval.gates)
                  and all(value == "PASS" for value in gates.values()))
        return 0 if passed else 3
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
