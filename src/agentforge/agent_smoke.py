"""Disposable integration demonstration using only deterministic fake edits."""

import hashlib
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from . import runtime
from .acceptance import AcceptanceService, GateApproval
from .agents import AgentProfile, AgentRequest, FakeAdapter, Limits
from .gate_engine import EvidenceStore, GateEngine, LocalExecutor
from .gate_spec import ExecutionPolicy, FileGate, GateError
from .portable import GateSpec, PortablePlan, Task
from .prompt_builder import PromptBinding, build_prompt
from .worktree import Worktrees


def fake_smoke() -> dict:
    with TemporaryDirectory(prefix="af-agent-smoke-") as directory:
        root = Path(directory)
        source, registry, logs = (root / name for name in ("source", "trees", "logs"))
        for path in (source, registry, logs):
            path.mkdir()
        git = ["git", "-C", str(source)]
        subprocess.run([*git, "init", "-b", "fixture"], capture_output=True, check=True, timeout=10)
        subprocess.run([*git, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "-c", "core.hooksPath=" + str(logs), "-c", "commit.gpgsign=false",
                        "commit", "--allow-empty", "-m", "Fixture"], capture_output=True, check=True, timeout=10)
        baseline = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True, timeout=10).strip()
        return _demonstrate(root, source, registry, logs, baseline)


def _demonstrate(root: Path, source: Path, registry: Path, logs: Path, baseline: str) -> dict:
    task = Task(id="T", milestone="M", title="Fixture", objective="Write the verified fixture",
                spec="fixture", depends_on=[], scope=["result.txt"], acceptance=["Independent file verification"],
                gates=[GateSpec(id="bytes", type="file")])
    plan = PortablePlan.model_validate({
        "schema_version": 1, "revision": 1, "milestones": [{"id": "M"}], "tasks": [task.model_dump()],
    })
    worktrees = Worktrees(registry)
    owned = worktrees.create(source, baseline)
    store = runtime.RuntimeStore(root / "state.sqlite")
    store.initialize("fixture", source, baseline, plan)
    reviewer = runtime.Review(reviewer="Independent synthetic reviewer", reference="fixture:review")
    store.approve("T", reviewer, expected=store.view().version)
    evidence = EvidenceStore(logs, hashlib.sha256(b"synthetic fixture only").digest())
    service = AcceptanceService(store, worktrees, owned, GateEngine(evidence, LocalExecutor()))
    gate = FileGate(
        id="bytes", declaration_digest=runtime.gate_digest(task.gates[0]), required=True, timeout=2,
        max_output=1024, max_bytes=1024, path="result.txt", predicate="sha256",
        sha256=hashlib.sha256(b"verified").hexdigest(),
    )
    approval = GateApproval(
        project_id="fixture", subject="task", identifier="T", revision=1, baseline_sha=baseline,
        gates=(gate,), scope=("result.txt",), decision=reviewer,
        policy=ExecutionPolicy(max_timeout=2, max_output=1024),
    )
    candidate = runtime.Candidate(sha=baseline, baseline_sha=baseline, plan_revision=1)
    outcomes = []
    events = []
    previous = ()
    failures = ()
    for mode, value in (("initial", "rejected"), ("repair", "verified")):
        store.ready("T", expected=store.view().version)
        store.start("T", mode, expected=store.view().version)
        version = store.view().version
        binding = PromptBinding(project_id="fixture", attempt_version=version, candidate=candidate,
                                write_scope=("result.txt",), protected=("tests",), remaining_attempts=int(mode == "initial"))
        manifest = build_prompt(mode, task, binding, limit=4096, prior_attempts=previous,
                                evidence_store=evidence, failures=failures)
        if failures and failures[0].digest.encode() not in manifest.prompt:
            raise GateError("Repair prompt omitted the authenticated failed gate")
        request = AgentRequest(
            project_id="fixture", task_id="T", attempt_version=version, candidate=candidate,
            owned=owned, scope=("result.txt",), context_digest=manifest.digest,
            profile=AgentProfile(id=f"fake-{mode}", provider="fake",
                                 limits=Limits(timeout=2, output_bytes=1024, context_bytes=4096)),
        )
        observation = FakeAdapter(worktrees, "success", (("result.txt", value),)).run(
            request, manifest.prompt, events.append, Event(),
        )
        sha = worktrees.checkpoint(owned, ("result.txt",), mode)
        candidate = candidate.model_copy(update={"sha": sha})
        store.finish("T", runtime.Attempt(id=mode, outcome="EXITED", exit_code=observation.exit_code),
                     expected=version, attempt_version=version, candidate=candidate)
        receipt = service.verify(approval, "bytes")
        outcome = evidence.read(receipt).outcome
        outcomes.append(outcome)
        if mode == "initial":
            if outcome != "FAIL":
                raise GateError("Initial candidate should fail independent verification")
            store.pause("T", runtime.BlockingReason(kind="IMPLEMENTATION", detail="Repair fixture file"),
                        expected=store.view().version)
            failures, previous = (receipt,), (observation,)
    ticket = service.prepare_review(approval)
    service.accept(approval, ticket, reviewer)
    if not runtime.RuntimeStore(store.path).view().is_accepted("T"):
        raise GateError("Fixture acceptance was not persisted")
    worktrees.cleanup(owned, confirmed=True)
    return {"provider": "fake", "gate_outcomes": outcomes, "events": len(events),
            "repair_used_authenticated_evidence": True, "fixture_acceptance_persisted": True}
