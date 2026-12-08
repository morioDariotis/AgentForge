import hashlib
import json
from importlib import import_module
from pathlib import Path
from threading import Event

import pytest

pytest.importorskip("pydantic")
acceptance = import_module("agentforge.acceptance")
agents = import_module("agentforge.agents")
engine = import_module("agentforge.gate_engine")
portable = import_module("agentforge.portable")
profiles = import_module("agentforge.agent_profiles")
runtime = import_module("agentforge.runtime")
scheduling = import_module("agentforge.scheduler")
spec = import_module("agentforge.gate_spec")
worktree = import_module("agentforge.worktree")

OPERATOR = runtime.Review(reviewer="Fixture operator", reference="task fixture approval")
REVIEWER = runtime.Review(reviewer="Independent synthetic reviewer", reference="verified exact snapshot")


@pytest.fixture
def scheduler(tmp_path):
    repo, trees, evidence = (tmp_path / name for name in ("repo", "trees", "evidence"))
    for path in (repo, trees, evidence):
        path.mkdir()
    manager = worktree.Worktrees(trees)
    tasks = []
    gates = {}
    manager._git(repo, "init", "-b", "fixture")
    for name in ("A", "B", "C", "D"):
        (repo / f"{name}.txt").write_bytes(b"baseline\n")
    manager._git(repo, "add", "--", ".")
    manager._git(repo, "commit", "-m", "Fixture baseline")
    baseline = manager._git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    for name, deps in (("A", []), ("B", ["A"]), ("C", ["B"]), ("D", [])):
        file = f"{name}.txt"
        gate = portable.GateSpec(id="bytes", type="file")
        task = portable.Task(id=name, title=name, milestone="M", spec="test.md", objective="Write correct",
                             acceptance=["Exact file contents match"], scope=[file], depends_on=deps, gates=[gate])
        tasks.append(task)
        gates[name] = acceptance.GateApproval(
            project_id="fixture", subject="task", identifier=name, revision=1, baseline_sha=baseline,
            scope=(file,), decision=OPERATOR, policy=spec.ExecutionPolicy(max_timeout=2, max_output=1024),
            gates=(spec.FileGate(id="bytes", declaration_digest=runtime.gate_digest(gate), required=True,
                                 timeout=2, max_output=1024, path=file, predicate="sha256",
                                 sha256=hashlib.sha256(b"correct").hexdigest(), max_bytes=1024),),
        )
    store = runtime.RuntimeStore(tmp_path / "runtime.sqlite")
    plan = portable.PortablePlan(schema_version=1, revision=1, milestones=[portable.Milestone(id="M")], tasks=tasks)
    store.initialize("fixture", repo, baseline, plan)
    limits = {"timeout_seconds": 2, "output_bytes": 1024, "context_bytes": 4096}
    schedule = scheduling.Schedule(
        chain="local", gates=gates, priorities={"A": 1, "D": 0},
        profiles=profiles.Profiles(
            profiles={"local_fast": profiles.ProfileEntry(provider="fake", max_attempts=2, **limits),
                      "local_strong": profiles.ProfileEntry(provider="fake", max_attempts=1, **limits)},
            chains={"local": profiles.Chain(profiles=("local_fast", "local_strong"))},
        ),
    )
    payloads = {}

    def fake(request):
        scenario, result = payloads.get(request.task_id, ("success", "correct"))
        return agents.FakeAdapter(manager, scenario, ((f"{request.task_id}.txt", result),) if result else ())

    return scheduling.Scheduler(
        store, manager, engine.EvidenceStore(evidence, b"fixture scheduler test material only"),
        schedule, fixture_adapter=fake,
    ), payloads, repo


def test_deterministic_order_and_repository_writer(scheduler):
    service, _, repo = scheduler
    before = service.runtime.view().version
    assert service.dry_run()["next"] is None
    assert service.runtime.view().version == before
    assert not (repo / ".git" / "agentforge-scheduler").exists()
    service.authorize_task("A", OPERATOR)
    service.authorize_task("D", OPERATOR)
    assert service.dry_run()["next"] == "D"
    with pytest.raises(spec.GateError, match="first"):
        service.prepare("step", task="A")
    with service._lease(), pytest.raises(spec.GateError, match="frontend"):
        service.prepare("step")
    prepared = service.prepare("step")
    assert prepared.task == "D"
    with pytest.raises(spec.GateError, match="Existing writer"):
        service.prepare("step")
    assert service.run(prepared.id).classification == "verification_passed"
    with pytest.raises(spec.GateError, match="replayed"):
        service.run(prepared.id)
    assert service.runtime.view().tasks["D"].state == "REVIEW_REQUIRED"
    assert (repo / "D.txt").read_bytes() == b"baseline\n"


def test_three_task_chain_requires_authenticated_evidence_and_explicit_acceptance(scheduler):
    service, payloads, _ = scheduler
    service.authorize_task("A", OPERATOR)
    payloads["A"] = ("failure", "")
    first = service.run(service.prepare("supervised").id)
    assert first.classification == "implementation_failure" and first.request.profile.id == "local_fast"
    service.authorize_task("A", OPERATOR)
    with pytest.raises(spec.GateError, match="exact prior candidate"):
        service.prepare("supervised")
    payloads["A"] = ("success", "wrong")
    repaired = service.prepare("supervised", start=first.candidate.sha, repair=OPERATOR)
    assert json.loads(repaired.prompt)["mode"] == "repair"
    failed = service.run(repaired.id)
    assert failed.classification == "candidate_failure"
    assert service.evidence.read(failed.receipts[0]).outcome == "FAIL"
    service.authorize_task("A", OPERATOR)
    payloads["A"] = ("success", "correct")
    escalated = service.prepare("supervised", start=failed.candidate.sha, repair=OPERATOR)
    assert escalated.request.profile.id == "local_strong"
    assert json.loads(escalated.prompt)["mode"] == "escalation"
    assert failed.receipts[0].digest in escalated.prompt
    passed = service.run(escalated.id)
    assert passed.classification == "verification_passed"
    with pytest.raises(spec.GateError, match="dependencies"):
        service.authorize_task("B", OPERATOR)
    ticket = service.review(passed.id)
    service.review(passed.id, ticket=ticket, decision=REVIEWER)
    for name, parent in (("B", passed), ("C", None)):
        service.authorize_task(name, OPERATOR)
        ready = service.prepare("supervised")
        if parent:
            assert ready.request.candidate == parent.candidate
        outcome = service.run(ready.id)
        assert outcome.classification == "verification_passed"
        service.review(ready.id, ticket=service.review(ready.id), decision=REVIEWER)
    assert set(runtime.RuntimeStore(service.runtime.path).view().accepted_dependencies()) == {"A", "B", "C"}


@pytest.mark.parametrize(("scenario", "expected"), [
    ("external", "external"), ("permission", "permission"), ("timeout", "timeout"),
    ("uncertain", "uncertain"), ("malformed", "infrastructure"), ("cancel", "cancelled"),
])
def test_only_attributed_failures_count(scheduler, scenario, expected):
    service, payloads, _ = scheduler
    payloads["A"] = (scenario, "")
    service.authorize_task("A", OPERATOR)
    attempt = service.prepare("step")
    state = service.run(attempt.id, cancel=Event())
    assert state.classification == expected
    assert service.runtime.view().tasks["A"].repairs == 0
    if scenario == "uncertain":
        assert state.stage == "reconcile"
        with pytest.raises(spec.GateError, match="Existing writer"):
            service.prepare("step")


def test_snapshot_mismatch_prevents_launch(scheduler):
    service, _, _ = scheduler
    service.authorize_task("A", OPERATOR)
    prepared = service.prepare("step")
    (Path(prepared.owned.root) / "A.txt").write_bytes(b"edited after preview")
    with pytest.raises(spec.GateError, match="clean at the exact candidate"):
        service.run(prepared.id)
    assert service.dry_run()["current"].stage == "prepared"


def test_exhaustion_blocks_task_without_releasing_dependency(scheduler):
    service, payloads, _ = scheduler
    payloads["A"] = ("failure", "")
    service.authorize_task("A", OPERATOR)
    last = None
    for profile in ("local_fast", "local_fast", "local_strong"):
        proposal = service.prepare("step", start=last.candidate.sha if last else None,
                                   repair=OPERATOR if last else None)
        assert proposal.request.profile.id == profile
        last = service.run(proposal.id)
        if profile == "local_fast":
            service.authorize_task("A", OPERATOR)
    view = service.runtime.view()
    assert view.tasks["A"].state == "BLOCKED" and view.tasks["A"].repairs == 3
    assert not view.is_accepted("A")
    with pytest.raises(spec.GateError, match="exhausted"):
        service.authorize_task("A", OPERATOR)
    with pytest.raises(spec.GateError, match="dependencies"):
        service.authorize_task("B", OPERATOR)
    assert service.dry_run()["next"] is None
