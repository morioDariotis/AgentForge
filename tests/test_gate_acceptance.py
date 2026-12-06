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
def fixture(tmp_path):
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
    authored = portable.GateSpec(id="controlled-check", type="command", argv=["python", "descriptive"])
    human = portable.GateSpec(id="human", type="manual")
    payload = {
        "id": "T", "milestone": "M", "title": "Synthetic", "spec": "docs/spec.md", "objective": "Verify",
        "scope": ["src"], "acceptance": ["Independent review"], "depends_on": [],
        "gates": [authored.model_dump(), human.model_dump()],
    }
    plan = portable.PortablePlan.model_validate({
        "schema_version": 1, "revision": 1, "milestones": [{"id": "M"}], "tasks": [payload],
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
        id=authored.id, declaration_digest=runtime.gate_digest(authored), required=True,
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


def test_interrupted_gate_is_recorded_and_blocks_runtime(fixture):
    service, approval, root = fixture
    candidate_attempt(service, approval, root, "repaired")
    cancelled = Event()
    cancelled.set()
    result = service.verify(approval, "controlled-check", cancel=cancelled)
    assert service.engine.store.read(result).outcome == "INTERRUPTED"
    view = service.runtime.view()
    assert view.tasks["T"].state == "BLOCKED" and view.tasks["T"].gates["controlled-check"].outcome == "ERROR"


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
