import subprocess
import sys
from importlib import import_module
from pathlib import Path
from threading import Event

import pytest

pytest.importorskip("pydantic")
orchestration = import_module("agentforge.acceptance")
gate_engine = import_module("agentforge.gate_engine")
worktree = import_module("agentforge.worktree")
runtime = import_module("agentforge.runtime")
portable = import_module("agentforge.portable")
spec = import_module("agentforge.gate_spec")


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def review(reference):
    return runtime.Review(reviewer="Independent fixture reviewer", reference=reference)


def manual(declaration):
    return spec.ManualGate(
        id=declaration.id, declaration_digest=runtime.gate_digest(declaration),
        required=True, timeout=1, max_output=1000,
    )


@pytest.fixture
def fixture(tmp_path, request):
    source, control, logs = (tmp_path / name for name in ("source", "control", "evidence"))
    for path in (source, control, logs):
        path.mkdir()
    (source / "src").mkdir()
    (source / "src" / "value.txt").write_text("baseline", encoding="utf-8")
    (source / "tests").mkdir()
    (source / "tests" / "test_baseline.py").write_text("assert True\n", encoding="utf-8")
    git(source, "init", "-b", "fixture")
    git(source, "add", ".")
    git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Fixture")
    baseline = git(source, "rev-parse", "HEAD")
    manager = worktree.Worktrees(control)
    owned = manager.create(source, baseline)
    store = runtime.RuntimeStore(tmp_path / "runtime.sqlite")
    variant = getattr(request, "param", None)
    authored = portable.GateSpec(
        id="controlled-check", type="command", argv=["python", "descriptive"], required=variant != "optional",
    )
    human = portable.GateSpec(id="human", type="manual")
    payload = {
        "id": "T", "milestone": "M", "title": "Synthetic", "spec": "docs/spec.md", "objective": "Verify",
        "scope": ["src"], "acceptance": ["Independent review"], "depends_on": [],
        "gates": [authored.model_dump(), human.model_dump()],
    }
    tasks = [payload]
    if variant == "dependent":
        tasks.append(payload | {"id": "B", "depends_on": ["T"], "scope": ["docs"], "gates": [human.model_dump()]})
    plan = portable.PortablePlan.model_validate({
        "schema_version": 1, "revision": 1, "milestones": [{"id": "M"}], "tasks": tasks,
    })
    store.initialize("fixture", source, baseline, plan)
    exe = Path(sys.executable).resolve()
    check = (
        "from pathlib import Path; print('PASS'); "
        "raise SystemExit(0 if Path('src/value.txt').read_text() == 'repaired' else 1)"
    )
    invoke = spec.Invocation(
        executable=str(exe), executable_digest=spec.file_digest(exe), cwd=".",
        arguments=("-I", "-S", "-c", check),
    )
    command = spec.CommandGate(
        id=authored.id, declaration_digest=runtime.gate_digest(authored), required=authored.required,
        timeout=2, max_output=1024, invocation=invoke,
    )
    policy = spec.ExecutionPolicy(commands=(invoke,), max_timeout=3, max_output=1024)
    approval = orchestration.GateApproval(
        project_id="fixture", subject="task", identifier="T", revision=1, baseline_sha=baseline, scope=("src",),
        decision=review("fixture:gate-authorization"), gates=(command, manual(human)), policy=policy,
    )
    evidence = gate_engine.EvidenceStore(logs, b"fixture verifier key only for tests" * 2)
    service = orchestration.AcceptanceService(store, manager, owned, gate_engine.GateEngine(evidence, gate_engine.LocalExecutor()))
    return service, approval, Path(owned.root)


def candidate_attempt(service, approval, root, value):
    store = service.runtime
    (root / "src" / "value.txt").write_text(value, encoding="utf-8")
    sha = service.worktrees.checkpoint(service.owned, approval.scope, f"Candidate {value}")
    candidate = runtime.Candidate(sha=sha, baseline_sha=approval.baseline_sha, plan_revision=1)
    if store.view().tasks["T"].approval is None:
        store.approve("T", review("fixture:task-approval"), expected=store.view().version)
    store.ready("T", expected=store.view().version)
    store.start("T", "fixture-attempt", expected=store.view().version)
    version = store.view().version
    store.finish("T", runtime.Attempt(id="fixture-attempt", outcome="EXITED", exit_code=0),
                 candidate=candidate, expected=version, attempt_version=version)
    return candidate


def verify_and_accept(service, approval):
    service.verify(approval, "controlled-check")
    pending = service.verify(approval, "human")
    service.decide_manual(approval, pending, review("fixture:manual"), passed=True)
    ticket = service.prepare_review(approval)
    service.accept(approval, ticket, review("fixture:independent"))
    return ticket


def test_end_to_end_reject_repair_review_and_reopen(fixture):
    service, approval, root = fixture
    store = service.runtime
    candidate_attempt(service, approval, root, "broken")
    failed = service.verify(approval, "controlled-check")
    evidence = service.engine.store.read(failed)
    assert evidence.outcome == "FAIL" and evidence.exit_code == 1
    assert b"PASS" in (service.engine.store.directory / failed.id / "stdout").read_bytes()
    with pytest.raises(spec.GateError, match="no verified PASS"):
        service.prepare_review(approval)
    store.pause("T", runtime.BlockingReason(kind="IMPLEMENTATION", detail="Repair fixture file"),
                expected=store.view().version)
    candidate = candidate_attempt(service, approval, root, "repaired")
    passing = service.verify(approval, "controlled-check")
    with pytest.raises(spec.GateError, match="human has no verified PASS"):
        service.prepare_review(approval)
    pending = service.verify(approval, "human")
    assert service.engine.store.read(pending).outcome == "REVIEW_REQUIRED"
    with pytest.raises(spec.GateError, match="human has no verified PASS"):
        service.prepare_review(approval)
    service.decide_manual(approval, pending, review("fixture:manual"), passed=True)
    stale = service.prepare_review(approval)
    fresh = service.verify(approval, "controlled-check")
    with pytest.raises(runtime.Conflict, match="version changed"):
        service.accept(approval, stale, review("fixture:old-review"))
    ticket = service.prepare_review(approval)
    assert ticket.digest != stale.digest and fresh.digest != passing.digest
    service.accept(approval, ticket, review("fixture:new-review"))
    replayed = runtime.RuntimeStore(store.path).view()
    assert replayed.is_accepted("T")
    assert replayed.tasks["T"].acceptance.candidate == candidate
    assert replayed.tasks["T"].acceptance.review_digest == ticket.digest


def test_artifact_replacement_and_changed_definition_block_review(fixture):
    service, approval, root = fixture
    candidate_attempt(service, approval, root, "repaired")
    receipt = service.verify(approval, "controlled-check")
    pending = service.verify(approval, "human")
    service.decide_manual(approval, pending, review("fixture:manual"), passed=True)
    ticket = service.prepare_review(approval)
    changed = approval.model_copy(update={
        "gates": (approval.gates[0].model_copy(update={"timeout": 1.0}), approval.gates[1]),
    })
    with pytest.raises(spec.GateError, match="does not match"):
        service.accept(changed, ticket, review("fixture:wrong-definition"))
    artifact = service.engine.store.directory / receipt.id / "stdout"
    artifact.write_bytes(b"replaced")
    with pytest.raises(spec.GateError, match="Artifact digest"):
        service.accept(approval, ticket, review("fixture:corrupted"))


def test_untrusted_receipt_and_dirty_candidate_cannot_authorize(fixture):
    service, approval, root = fixture
    store = service.runtime
    candidate = candidate_attempt(service, approval, root, "repaired")
    view = store.view()
    gate = view.task("T").gates[0]
    store.record_gate("T", runtime.GateEvidence(
        gate_id=gate.id, outcome="PASS", candidate=candidate, definition_digest=runtime.gate_digest(gate),
        reference="agent claim", attempt_version=view.tasks["T"].execution.start_version,
    ), expected=view.version)
    with pytest.raises(spec.GateError, match="not authenticated"):
        service.prepare_review(approval)
    (root / "src" / "value.txt").write_text("changed after commit", encoding="utf-8")
    receipt = service.verify(approval, "controlled-check")
    assert service.engine.store.read(receipt).outcome == "ERROR"
    with pytest.raises(spec.GateError, match="not clean"):
        service.prepare_review(approval)


def test_cancel_before_launch_is_recorded_without_process_uncertainty(fixture):
    service, approval, root = fixture
    candidate_attempt(service, approval, root, "repaired")
    cancelled = Event()
    cancelled.set()
    result = service.verify(approval, "controlled-check", cancel=cancelled)
    evidence = service.engine.store.read(result)
    assert (evidence.outcome, evidence.process_state) == ("INTERRUPTED", "NOT_STARTED")
    view = service.runtime.view()
    assert view.verification is None and view.tasks["T"].gates["controlled-check"].outcome == "ERROR"


def test_milestone_ticket_binds_task_acceptance_even_with_same_candidate(fixture):
    service, approval, root = fixture
    candidate = candidate_attempt(service, approval, root, "repaired")
    verify_and_accept(service, approval)
    store = service.runtime
    first_event = store.view().tasks["T"].acceptance.event_version
    gate = portable.GateSpec(id="milestone", type="manual")
    milestone_approval = approval.model_copy(update={
        "subject": "milestone", "identifier": "M", "gates": (manual(gate),),
    })
    store.define_milestone_gate("M", gate, approval.decision, expected=store.view().version)
    pending = service.verify(milestone_approval, "milestone", candidate=candidate)
    passing = service.decide_manual(milestone_approval, pending, review("fixture:milestone-gate"), passed=True)
    ticket = service.prepare_review(milestone_approval)

    store.invalidate("T", review("fixture:replace-task-evidence"), expected=store.view().version)
    store.ready("T", expected=store.view().version)
    store.start("T", "same-candidate", expected=store.view().version)
    version = store.view().version
    store.finish("T", runtime.Attempt(id="same-candidate", outcome="EXITED", exit_code=0),
                 expected=version, attempt_version=version, candidate=candidate)
    verify_and_accept(service, approval)
    view = store.view()
    assert view.tasks["T"].acceptance.event_version != first_event
    with pytest.raises(runtime.Conflict):
        service.accept(milestone_approval, ticket, review("fixture:stale-milestone"))
    # Even explicitly replaying a receipt's old task binding at a fresh sequence is rejected.
    signed = service.engine.store.read(passing)
    replayed = runtime.GateEvidence(
        gate_id=gate.id, outcome="PASS", candidate=candidate,
        definition_digest=runtime.gate_digest(gate), reference="fixture:delayed",
    )
    with pytest.raises(runtime.Conflict, match="stale task binding"):
        store.record_milestone_gate("M", replayed, expected=view.version, dependencies=signed.context.dependencies)
    pending = service.verify(milestone_approval, "milestone", candidate=candidate)
    service.decide_manual(milestone_approval, pending, review("fixture:current-milestone-gate"), passed=True)
    ticket = service.prepare_review(milestone_approval)
    service.accept(milestone_approval, ticket, review("fixture:current-milestone"))
    assert store.view().milestone("M").acceptance.review_digest == ticket.digest


def test_protected_test_edit_requires_an_exact_separate_tree_approval(fixture):
    service, approval, root = fixture
    path = root / "tests" / "test_baseline.py"
    path.write_text("assert False\n", encoding="utf-8")
    with pytest.raises(spec.GateError, match="Protected"):
        service.worktrees.checkpoint(service.owned, (*approval.scope, "tests"), "Protected edit")
    git(root, "add", "tests/test_baseline.py")
    tree = git(root, "write-tree")
    allowed = worktree.ProtectedApproval(
        tree=tree, paths=("tests/test_baseline.py",), decision=review("fixture:separate-protected-file-review"),
    )
    path.write_text("assert 1 == 2\n", encoding="utf-8")
    with pytest.raises(spec.GateError, match="independently approved"):
        service.worktrees.checkpoint(service.owned, (*approval.scope, "tests"), "Changed edit", approval=allowed)
    path.write_text("assert False\n", encoding="utf-8")
    assert service.worktrees.checkpoint(service.owned, (*approval.scope, "tests"), "Reviewed edit", approval=allowed)


@pytest.mark.parametrize("fixture", ["optional"], indirect=True)
def test_uncertain_optional_gate_blocks_acceptance_until_reconciled(fixture):
    service, approval, root = fixture
    store = service.runtime
    candidate_attempt(service, approval, root, "repaired")
    pending = service.verify(approval, "human")
    service.decide_manual(approval, pending, review("fixture:manual"), passed=True)
    old_ticket = service.prepare_review(approval)
    executor = service.engine.executor

    class Interrupted:
        def run(self, *args):
            assert store.view().verification.status == "IN_FLIGHT"
            return gate_engine.ProcessResult("INTERRUPTED", process_state="UNCERTAIN")

    service.engine.executor = Interrupted()
    receipt = service.verify(approval, "controlled-check")
    assert service.engine.store.read(receipt).process_state == "UNCERTAIN"
    reopened = runtime.RuntimeStore(store.path)
    view = reopened.view()
    assert view.verification.status == "UNCERTAIN"
    assert receipt.digest in view.verification.evidence
    with pytest.raises(runtime.Conflict):
        service.accept(approval, old_ticket, review("fixture:stale"))
    with pytest.raises(runtime.Conflict, match="reconciliation"):
        service.prepare_review(approval)
    with pytest.raises(runtime.Conflict, match="reconciliation"):
        reopened.revise_plan(view.plan, base_revision=1, baseline_sha=view.baseline_sha,
                             decision=review("fixture:revision"), expected=view.version)
    with pytest.raises(runtime.Conflict, match="reconciliation"):
        reopened.invalidate("T", review("fixture:invalidation"), expected=view.version)
    service.reconcile(view.verification.id, review("fixture:operator-confirmed-no-live-process"))
    assert reopened.view().verification is None
    service.engine.executor = executor
    assert service.engine.store.read(service.verify(approval, "controlled-check")).outcome == "PASS"
    service.accept(approval, service.prepare_review(approval), review("fixture:after-reconciliation"))


@pytest.mark.parametrize("fixture", ["dependent"], indirect=True)
def test_optimistic_conflict_keeps_in_flight_record_on_reopen(fixture):
    service, approval, root = fixture
    store = service.runtime
    candidate_attempt(service, approval, root, "repaired")
    executor = service.engine.executor

    class ConcurrentApproval:
        def run(self, *args):
            view = store.view()
            assert view.verification.status == "IN_FLIGHT"
            runtime.RuntimeStore(store.path).approve("B", review("fixture:parallel-approval"), expected=view.version)
            return gate_engine.ProcessResult("TIMEOUT", process_state="UNCERTAIN")

    service.engine.executor = ConcurrentApproval()
    with pytest.raises(runtime.Conflict, match="Expected runtime version"):
        service.verify(approval, "controlled-check")
    pending = runtime.RuntimeStore(store.path).view().verification
    assert pending.status == "IN_FLIGHT" and pending.gate_id == "controlled-check"
    with pytest.raises(runtime.Conflict, match="reconciliation"):
        service.verify(approval, "controlled-check")
    service.reconcile(pending.id, review("fixture:operator-reconciled"))
    service.engine.executor = executor
    assert service.engine.store.read(service.verify(approval, "controlled-check")).outcome == "PASS"


@pytest.mark.parametrize("fixture", ["dependent"], indirect=True)
def test_dependent_and_milestone_require_actual_git_composition(fixture):
    service, approval, root = fixture
    first = candidate_attempt(service, approval, root, "repaired")
    verify_and_accept(service, approval)
    store, worktrees = service.runtime, service.worktrees
    original = Path(service.owned.repository)
    gate = store.view().task("B").gates[0]
    approved_b = approval.model_copy(update={"identifier": "B", "scope": ("docs",), "gates": (manual(gate),)})
    uncomposed = worktrees.create(original, approval.baseline_sha)
    composed = worktrees.create(original, approval.baseline_sha, start=first.sha)
    store.approve("B", review("fixture:approve-B"), expected=store.view().version)

    def finish_b(owned, prerequisites=()):
        docs = Path(owned.root) / "docs"
        docs.mkdir()
        (docs / "B.txt").write_text("B integrated", encoding="utf-8")
        sha = worktrees.checkpoint(owned, ("docs",), "Implement B", prerequisites=prerequisites)
        candidate = runtime.Candidate(sha=sha, baseline_sha=approval.baseline_sha, plan_revision=1)
        store.ready("B", expected=store.view().version)
        store.start("B", "fixture-B", expected=store.view().version)
        version = store.view().version
        store.finish("B", runtime.Attempt(id="fixture-B", outcome="EXITED", exit_code=0),
                     expected=version, attempt_version=version, candidate=candidate)
        return candidate

    finish_b(uncomposed)
    wrong = orchestration.AcceptanceService(store, worktrees, uncomposed, service.engine)
    with pytest.raises(spec.GateError, match="missing required ancestor"):
        wrong.verify(approved_b, "human")
    with pytest.raises(spec.GateError, match="missing required ancestor"):
        wrong.prepare_review(approved_b)
    store.pause("B", runtime.BlockingReason(kind="IMPLEMENTATION", detail="Compose the prerequisite"),
                expected=store.view().version)
    second = finish_b(composed, (first.sha,))
    integrated = orchestration.AcceptanceService(store, worktrees, composed, service.engine)
    observed = worktrees.observe(composed, second, ("docs",), prerequisites=(first.sha,))
    assert observed.changed_paths == ("docs/B.txt",)
    pending = integrated.verify(approved_b, "human")
    record = service.engine.store.read(pending)
    assert record.context.dependencies["T"].candidate == first
    assert record.context.composition_digest == observed.composition_digest
    integrated.decide_manual(approved_b, pending, review("fixture:manual-B"), passed=True)
    integrated.accept(approved_b, integrated.prepare_review(approved_b), review("fixture:accept-B"))

    gate = portable.GateSpec(id="integrated", type="command", argv=["python", "descriptive"])
    store.define_milestone_gate("M", gate, approval.decision, expected=store.view().version)
    check = (
        "from pathlib import Path; assert Path('src/value.txt').read_text() == 'repaired'; "
        "assert Path('docs/B.txt').read_text() == 'B integrated'"
    )
    inv = approval.policy.commands[0].model_copy(update={
        "arguments": ("-I", "-S", "-c", check),
    })
    trusted = spec.CommandGate(id=gate.id, declaration_digest=runtime.gate_digest(gate), required=True,
                               timeout=2, max_output=1024, invocation=inv)
    final = approval.model_copy(update={
        "subject": "milestone", "identifier": "M", "scope": ("src", "docs"), "gates": (trusted,),
        "policy": approval.policy.model_copy(update={"commands": (inv,)}),
    })
    with pytest.raises(spec.GateError, match="missing required ancestor"):
        service.verify(final, "integrated", candidate=first)
    result = integrated.verify(final, "integrated", candidate=second)
    assert service.engine.store.read(result).outcome == "PASS"
    integrated.accept(final, integrated.prepare_review(final), review("fixture:accept-milestone"))
    assert runtime.RuntimeStore(store.path).view().milestone("M").acceptance.candidate == second
