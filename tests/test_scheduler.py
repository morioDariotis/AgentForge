import hashlib
import json
from dataclasses import replace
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
adapter = import_module("agentforge.docker_adapter")
container = import_module("agentforge.docker_backend")
bundle = import_module("agentforge.workspace_bundle")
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
    service = replace(service, runtime=runtime.RuntimeStore(service.runtime.path))
    service.authorize_task("A", OPERATOR)
    assert service.repair_hint("supervised") == failed.candidate.sha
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


@pytest.mark.parametrize("reason", ["repeated_call", "protocol", "context_limit", "request_limit"])
def test_escalation_retains_exact_gate_evidence_after_unexported_failure(scheduler, monkeypatch, reason):
    service, payloads, _ = scheduler
    service.authorize_task("A", OPERATOR)
    prerequisite = service.run(service.prepare("supervised").id)
    service.review(prerequisite.id, ticket=service.review(prerequisite.id), decision=REVIEWER)
    service.authorize_task("B", OPERATOR)
    payloads["B"] = ("success", "wrong")
    failed = service.run(service.prepare("supervised").id)
    assert failed.classification == "candidate_failure"
    original_run = agents.FakeAdapter.run

    def failed_run(self, *args, **kwargs):
        result = original_run(self, *args, **kwargs)
        if reason == "protocol":
            return result.model_copy(update={"protocol_failure": "invalid_call_count"})
        if reason == "context_limit":
            return result.model_copy(update={"resource_failure": reason})
        return result

    monkeypatch.setattr(agents.FakeAdapter, "run", failed_run)
    payloads["B"] = ("failure", "")
    service.authorize_task("B", OPERATOR)
    repair = service.prepare("supervised", start=failed.candidate.sha, repair=OPERATOR)
    stopped = service.run(repair.id)
    assert stopped.classification == "implementation_failure" and stopped.candidate == failed.candidate
    assert not stopped.paths and not stopped.receipts and not stopped.failures
    service.authorize_task("B", OPERATOR)
    escalation = service.prepare("supervised", start=stopped.candidate.sha, repair=OPERATOR)
    prompt = json.loads(escalation.prompt)
    assert prompt["mode"] == "escalation" and escalation.request.dependencies == failed.request.dependencies
    assert [row["source"] for row in prompt["context"] if row["origin"] == "log"] == [
        f"gate:bytes:{failed.failures[0].digest}",
    ]
    assert any("IMPLEMENTATION_FAILURE" in row["text"] for row in prompt["context"] if row["origin"] == "agent_output")
    if reason == "protocol":
        assert prompt["protocol_feedback"]["rule"] == "invalid_call_count"
    if reason == "context_limit":
        assert prompt["resource_feedback"]["reason"] == "context_limit"
    dependencies = dict(failed.request.dependencies)
    dependency = dependencies["A"]
    changed = {"A": dependency.model_copy(update={"event_version": dependency.event_version + 1})}
    for candidate, bindings in (
        (failed.candidate.model_copy(update={"sha": prerequisite.candidate.sha}), dependencies),
        (failed.candidate.model_copy(update={"plan_revision": 2}), dependencies),
        (failed.candidate, changed),
    ):
        assert scheduling._repair_feedback((failed, stopped), stopped, candidate, bindings) is None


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


def test_external_resume_preserves_history_and_exact_baseline(scheduler):
    service, payloads, _ = scheduler
    payloads["A"] = ("external", "")
    service.authorize_task("A", OPERATOR)
    original = service.run(service.prepare("step").id)
    assert original.classification == "external"
    restarted = replace(service, runtime=runtime.RuntimeStore(service.runtime.path))
    restarted.resume(original.id, original.candidate.sha, OPERATOR)
    restarted.authorize_task("A", OPERATOR)
    replacement = restarted.prepare("step")
    assert replacement.id != original.id and replacement.request.candidate == original.request.candidate
    assert restarted.attempt_record(original.id).classification == "external"
    assert restarted.runtime.view().tasks["A"].repairs == 0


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


def test_pause_resume_and_cancel_across_frontends(scheduler):
    service, _, _ = scheduler
    service.authorize_task("A", OPERATOR)
    prepared = service.prepare("step")
    restarted = replace(service, runtime=runtime.RuntimeStore(service.runtime.path))
    restarted.control("pause")
    with pytest.raises(spec.GateError, match="paused"):
        service.run(prepared.id)
    with pytest.raises(spec.GateError, match="exact snapshot"):
        restarted.resume(prepared.id, "1" * 40, OPERATOR)
    restarted.resume(prepared.id, prepared.request.candidate.sha, OPERATOR)
    restarted.control("cancel", prepared.id)
    assert service.run(prepared.id).classification == "cancelled"
    assert restarted.runtime.view().tasks["A"].state == "CANCELLED"
    restarted.resume(prepared.id, prepared.request.candidate.sha, OPERATOR)
    restarted.authorize_task("A", OPERATOR)
    assert restarted.prepare("step").id != prepared.id


@pytest.mark.parametrize("phase", ["launched", "exported", "checkpointed", "verifying", "before_acceptance"])
def test_restart_reconciles_exact_crash_boundary(scheduler, phase):
    service, _, _ = scheduler
    service.authorize_task("A", OPERATOR)
    prepared = service.prepare("supervised")
    request = prepared.request
    restarted = replace(service, runtime=runtime.RuntimeStore(service.runtime.path))
    with service._lease() as journal:
        service._update(journal, prepared, stage="running")
    if phase == "launched":
        stopped = restarted.recover(prepared.id, REVIEWER)
        assert stopped.classification == "infrastructure"
        assert restarted.runtime.view().tasks["A"].state == "INTERRUPTED"
        return
    (Path(request.owned.root) / "A.txt").write_bytes(b"correct")
    if phase == "exported":
        with pytest.raises(spec.GateError, match="clean at the exact candidate"):
            restarted.recover(prepared.id, REVIEWER)
        with pytest.raises(spec.GateError, match="Existing writer"):
            restarted.prepare("step")
        return
    sha = service.worktrees.checkpoint(request.owned, request.scope, "Fixture crash checkpoint")
    if phase == "checkpointed":
        with pytest.raises(spec.GateError, match="clean at the exact candidate"):
            restarted.recover(prepared.id, REVIEWER)
        assert restarted.recover(prepared.id, REVIEWER, snapshot=sha).candidate.sha == sha
        assert restarted.runtime.view().tasks["A"].state == "INTERRUPTED"
        return
    current = restarted.runtime.view()
    candidate = request.candidate.model_copy(update={"sha": sha})
    restarted.runtime.finish("A", runtime.Attempt(id=prepared.id, outcome="EXITED", exit_code=0),
                             expected=current.version, attempt_version=request.attempt_version, candidate=candidate)
    if phase == "before_acceptance":
        restarted._service(request.owned).verify(restarted.schedule.gates["A"], "bytes")
        restarted.runtime.request_review("A", expected=restarted.runtime.view().version)
    recovered = restarted.recover(prepared.id, REVIEWER)
    if phase == "verifying":
        assert recovered.classification == "verification_pending"
        recovered = restarted.reverify(prepared.id, REVIEWER)
    assert recovered.classification == "verification_passed"
    assert not restarted.runtime.view().is_accepted("A")
    restarted.review(prepared.id, ticket=restarted.review(prepared.id), decision=REVIEWER)
    assert restarted.runtime.view().is_accepted("A")
import base64


def test_generic_docker_scheduler_handoff_uses_one_af02_completion(scheduler, monkeypatch, tmp_path):
    service, _, _ = scheduler
    image = "sha256:" + "1" * 64
    endpoint = "http://127.0.0.1:11434"
    model = adapter.LocalIdentity(endpoint=endpoint, version="fixture", model="selected:9b", digest="a" * 64,
                                  size=1, context_length=8192)
    monkeypatch.setattr(adapter, "observe_identity", lambda *args: model)

    class ControlledDocker(container.DockerBackend):
        def discover(self):
            return True

        def supports_workspace_bundle(self, selected):
            return selected == image

        def toolchain(self, selected):
            assert selected == image
            return "2.4.3", "b" * 64

        def run_workspace(self, run_id, selected, argv, *, identity, timeout, limit, cancel, persist, seed, progress):
            assert selected == image and identity == model and not cancel.is_set()
            assert (self.state / (run_id + ".consumed")).is_file()
            material = json.loads(seed)
            assert list(bundle.decode(json.dumps(material["files"]).encode())) == ["A.txt"]
            assert material["writes"] == ["A.txt"]
            assert "A.txt" in material["prompt"] and argv[1].endswith("generic_workspace.py")
            progress(1, 1)
            event = base64.b64encode(b'{"type":"step_finish","part":{}}')
            observation = engine.ProcessResult("EXITED", 0, stderr=b"AF03_EVENT " + event, process_state="COMPLETED")
            result = persist(observation, bundle.encode({"A.txt": b"correct"}))
            return {"evidence": result, "resources_removed": True}

    state = tmp_path / "docker"
    state.mkdir()
    grants = (agents.CapabilityGrant(capability="repository_read", scope="A.txt"),
              agents.CapabilityGrant(capability="repository_write", scope="A.txt"),
              agents.CapabilityGrant(capability="shell_network", scope=endpoint))
    profile = profiles.ProfileEntry(
        provider="opencode", model="ollama/selected:9b", timeout_seconds=2, context_bytes=4096,
        requested=grants, approvals=tuple(agents.CapabilityApproval(grant=grant, decision_ref="fixture") for grant in grants),
    )
    schedule = service.schedule.model_copy(update={
        "coding_image": image, "profiles": profiles.Profiles(
            profiles={"local_fast": profile}, chains={"local": profiles.Chain(profiles=("local_fast",))},
        ),
    })
    service = replace(service, schedule=schedule, coding=ControlledDocker(tmp_path / "docker.exe", state))
    service.authorize_task("A", OPERATOR)
    preview = service.prepare("step")
    events = []
    with pytest.raises(spec.GateError, match="exact Docker preview"):
        service.run(preview.id, digest="0" * 64)
    assert not list(state.glob("*.consumed"))
    result = service.run(preview.id, digest=spec.fingerprint(preview.approval), emit=events.append)
    assert result.classification == "verification_passed" and result.paths == ("A.txt",)
    assert service.evidence.read(result.receipts[0]).context.candidate == result.candidate
    assert any(event.kind == "progress" for event in events)
    assert not service.runtime.view().is_accepted("A")
    kinds = [kind for _, kind, _ in service.runtime.events()]
    assert kinds.count("finish") == kinds.count("record_gate") == 1
    assert "correct" in service.candidate_diff(result.id)
