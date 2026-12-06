import sqlite3
from importlib import import_module

import pytest

pytest.importorskip("pydantic")
runtime = import_module("agentforge.runtime")
portable = import_module("agentforge.portable")
readiness = import_module("agentforge.readiness")
BASE = "a" * 40
CANDIDATE = "b" * 40


def task(id_, deps=(), **metadata):
    return {
        "id": id_, "milestone": "M", "title": id_, "objective": id_, "spec": "docs/spec.md",
        "depends_on": list(deps), "scope": ["docs"], "acceptance": ["Independent review"],
        **metadata,
    }


def plan(*tasks, revision=1):
    return portable.PortablePlan.model_validate({
        "schema_version": 1, "revision": revision, "milestones": [{"id": "M"}], "tasks": list(tasks),
    })


def review():
    return runtime.Review(reviewer="independent reviewer", reference="review:1")


def binding(revision=1):
    return runtime.Candidate(sha=CANDIDATE, baseline_sha=BASE, plan_revision=revision)


@pytest.fixture
def store(tmp_path):
    result = runtime.RuntimeStore(tmp_path / "runtime.sqlite")
    result.initialize("fixture", tmp_path, BASE, plan(
        task("A", gates=[{"id": "check", "type": "manual"}]), task("B", ["A"]),
    ))
    return result


def verifying(store, task_id="A"):
    store.approve(task_id, review(), expected=store.view().version)
    store.ready(task_id, expected=store.view().version)
    store.start(task_id, "attempt-1", expected=store.view().version)
    store.finish(task_id, runtime.Attempt(id="attempt-1", outcome="EXITED", exit_code=0),
                 candidate=binding(), expected=store.view().version)


def evidence(store, outcome="PASS", **overrides):
    fields = {
        "gate_id": "check", "outcome": outcome, "candidate": binding(), "reference": "fixture:gate",
        "definition_digest": runtime.gate_digest(store.view().task("A").gates[0]),
    }
    return runtime.GateEvidence(**(fields | overrides))


def accept_a(store):
    verifying(store)
    store.record_gate("A", evidence(store), expected=store.view().version)
    store.request_review("A", expected=store.view().version)
    store.accept("A", binding(), review(), expected=store.view().version)


def test_reopen_and_reconstruct_accepted_evidence(store):
    accept_a(store)
    view = runtime.RuntimeStore(store.path).view()
    assert view.project_id == "fixture" and view.baseline_sha == BASE
    assert view.is_accepted("A")
    record = view.tasks["A"].acceptance
    assert record.candidate == binding()
    assert record.decision == review()
    assert record.gate_definitions["check"] == record.evidence["check"].definition_digest
    assert [kind for _, kind, _ in store.events()] == [
        "initialized", "approve", "ready", "start", "finish", "record_gate", "request_review", "accept",
    ]
    assert view.version == store.events()[-1][0]
    view.tasks["A"].gates.clear()
    assert store.view().tasks["A"].gates


def test_missing_prerequisites_and_approval_do_not_advance_version(store):
    with pytest.raises(runtime.RuntimeError, match="explicit approval"):
        store.ready("A", expected=1)
    store.approve("B", review(), expected=1)
    with pytest.raises(runtime.RuntimeError, match="Prerequisites"):
        store.ready("B", expected=2)
    assert store.view().version == 2
    assert store.view().tasks["B"].state == "PLANNED"
    accept_a(store)
    store.ready("B", expected=store.view().version)
    assert store.view().tasks["B"].state == "READY"


def test_stale_writer_and_illegal_transition_are_rejected(store):
    other = runtime.RuntimeStore(store.path)
    token = other.view().version
    store.approve("A", review(), expected=token)
    with pytest.raises(runtime.Conflict):
        other.approve("B", review(), expected=token)
    with pytest.raises(runtime.RuntimeError, match="Cannot start"):
        other.start("A", "attempt", expected=token + 1)
    assert len(other.events()) == 2


def test_required_gate_and_explicit_review(store):
    verifying(store)
    with pytest.raises(runtime.RuntimeError, match="Cannot accept"):
        store.accept("A", binding(), review(), expected=store.view().version)
    for result in (None, "FAIL", "SKIPPED"):
        if result is not None:
            store.record_gate("A", evidence(store, result), expected=store.view().version)
        store.request_review("A", expected=store.view().version)
        token = store.view().version
        with pytest.raises(runtime.RuntimeError, match="passing evidence"):
            store.accept("A", binding(), review(), expected=token)
        assert store.view().version == token


@pytest.mark.parametrize("override", [
    {"definition_digest": "0" * 64}, {"candidate": binding(2)}, {"gate_id": "unknown"},
])
def test_mismatched_gate_evidence_is_rejected(store, override):
    verifying(store)
    token = store.view().version
    with pytest.raises(runtime.RuntimeError, match="does not match"):
        store.record_gate("A", evidence(store, **override), expected=token)
    assert store.view().version == token
    assert store.view().tasks["A"].gates == {}


@pytest.mark.parametrize("kind", ["EXTERNAL", "PERMISSION", "VERIFICATION", "IMPLEMENTATION"])
def test_typed_blocking_reason_and_repair_accounting(store, kind):
    reason = runtime.BlockingReason(kind=kind, detail="Fixture blocks progress")
    store.pause("A", reason, expected=1)
    record = store.view().tasks["A"]
    assert record.reason == reason
    assert record.repairs == (1 if kind == "IMPLEMENTATION" else 0)
    if kind == "IMPLEMENTATION":
        assert record.state == "RETRY_PENDING"
    else:
        assert record.state == "BLOCKED"
        store.resume("A", review(), expected=2)
        assert store.view().tasks["A"].state == "PLANNED"
        assert store.events()[-1][2].decision == review()


def test_interrupted_attempt_remains_distinct(store):
    store.approve("A", review(), expected=1)
    store.ready("A", expected=2)
    store.start("A", "attempt-1", expected=3)
    reason = runtime.BlockingReason(kind="EXTERNAL", detail="Fixture process interrupted")
    with pytest.raises(runtime.RuntimeError, match="active attempt"):
        store.finish("A", runtime.Attempt(id="wrong", outcome="INTERRUPTED"), reason=reason, expected=4)
    store.finish("A", runtime.Attempt(id="attempt-1", outcome="INTERRUPTED"), reason=reason, expected=4)
    state = store.view().tasks["A"]
    assert (state.state, state.attempt.outcome, state.reason.kind, state.repairs) == (
        "INTERRUPTED", "INTERRUPTED", "EXTERNAL", 0,
    )


def test_transaction_rolls_back_after_plan_insert(tmp_path, monkeypatch):
    store = runtime.RuntimeStore(tmp_path / "runtime.sqlite")
    original = store._append

    def fail(*args):
        original(*args)
        raise ValueError("fixture failure after writing the event")

    monkeypatch.setattr(store, "_append", fail)
    with pytest.raises(ValueError, match="fixture failure"):
        store.initialize("fixture", tmp_path, BASE, plan(task("A")))
    with sqlite3.connect(store.path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM sqlite_schema").fetchone() == (0,)
    monkeypatch.setattr(store, "_append", original)
    assert store.initialize("fixture", tmp_path, BASE, plan(task("A"))).version == 1


def test_migration_versions_and_append_only_tables(store, tmp_path):
    with sqlite3.connect(store.path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        for sql in ("UPDATE plans SET baseline_sha = 'tampered'", "DELETE FROM events"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                db.execute(sql)
    future = runtime.RuntimeStore(tmp_path / "future.sqlite")
    with sqlite3.connect(future.path) as db:
        db.execute("PRAGMA user_version = 99")
    with pytest.raises(runtime.RuntimeError, match="Unsupported.*99"):
        future.initialize("fixture", tmp_path, BASE, plan(task("A")))
    absent = runtime.RuntimeStore(tmp_path / "absent.sqlite")
    with pytest.raises(sqlite3.OperationalError):
        absent.view()
    assert not absent.path.exists()


def test_branching_readiness_uses_explicit_approval(tmp_path):
    store = runtime.RuntimeStore(tmp_path / "branch.sqlite")
    store.initialize("fixture", tmp_path, BASE, plan(
        task("D", ["B", "C"]), task("C", ["A"], required=False),
        task("B", ["A"]), task("A", readiness="APPROVED"),
    ))
    initial = readiness.readiness(store.view())
    assert [item.task_id for item in initial] == ["A", "B", "C", "D"]
    assert initial[0].authored_readiness == "APPROVED"
    assert initial[0].reasons == ("approval_required",)
    assert readiness.next_task(store.view()) is None
    for task_id in ("D", "C", "B"):
        store.approve(task_id, review(), expected=store.view().version)
    assert readiness.next_task(store.view()) is None
    verifying(store)
    store.request_review("A", expected=store.view().version)
    store.accept("A", binding(), review(), expected=store.view().version)
    assert readiness.next_task(store.view()) == "B"
    view = store.view()
    progress = readiness.progress(view)[0]
    assert progress.decomposition == readiness.Counts(4, 4)
    assert progress.required_execution == readiness.Counts(1, 3)
    assert progress.optional_execution == readiness.Counts(0, 1)
    assert readiness.readiness(view)[-1].reasons == ("dependency:B", "dependency:C")


def test_milestone_requires_gate_and_independent_decision(store):
    accept_a(store)
    verifying(store, "B")
    store.request_review("B", expected=store.view().version)
    store.accept("B", binding(), review(), expected=store.view().version)
    assert not readiness.progress(store.view())[0].passed
    gate = portable.GateSpec(id="final", type="manual")
    store.define_milestone_gate("M", gate, review(), expected=store.view().version)
    result = runtime.GateEvidence(
        gate_id=gate.id, outcome="FAIL", candidate=binding(), definition_digest=runtime.gate_digest(gate),
        reference="fixture:milestone",
    )
    store.record_milestone_gate("M", result, expected=store.view().version)
    assert "milestone_gate:FAIL" in readiness.progress(store.view())[0].reasons
    with pytest.raises(runtime.RuntimeError, match="passing gate"):
        store.accept_milestone("M", binding(), review(), expected=store.view().version)
    result.outcome = "PASS"
    store.record_milestone_gate("M", result, expected=store.view().version)
    assert readiness.progress(store.view())[0].reasons == ("independent_acceptance_required",)
    store.accept_milestone("M", binding(), review(), expected=store.view().version)
    assert readiness.progress(store.view())[0].passed
    store.invalidate("A", review(), expected=store.view().version)
    view = store.view()
    assert (view.tasks["A"].state, view.tasks["B"].state) == ("STALE", "STALE")
    assert view.milestone("M").acceptance is None
    assert readiness.progress(view)[0].required_execution == readiness.Counts(0, 2)


def test_empty_milestone_and_optional_tasks(tmp_path):
    data = plan(task("A", required=False)).model_dump()
    data["milestones"].append({"id": "EMPTY"})
    store = runtime.RuntimeStore(tmp_path / "empty.sqlite")
    store.initialize("fixture", tmp_path, BASE, portable.PortablePlan.model_validate(data))
    empty, optional = readiness.progress(store.view())
    assert empty.required_execution == empty.decomposition == readiness.Counts(0, 0)
    assert not empty.passed and "empty_milestone" in empty.reasons
    assert optional.required_execution == readiness.Counts(0, 0)
    assert optional.optional_execution == readiness.Counts(0, 1)
    assert "required_tasks_pending" not in optional.reasons
    with pytest.raises(runtime.RuntimeError, match="Empty milestones"):
        store.accept_milestone("EMPTY", binding(), review(), expected=store.view().version)


def test_revision_restarts_approvals_and_marks_previous_acceptance_stale(store):
    accept_a(store)
    before = store.view()
    revised = plan(task("A"), task("B", ["A"]), revision=2)
    view = store.revise_plan(revised, base_revision=1, baseline_sha=BASE,
                             decision=review(), expected=before.version)
    assert view.plan.revision == 2 and view.tasks["A"].state == "STALE"
    assert view.tasks["A"].approval is None and not view.is_accepted("A")
    assert "dependency:A" in readiness.readiness(view)[1].reasons
    assert store.events()[-2][2].tasks["A"].acceptance.candidate == binding()
    with pytest.raises(runtime.Conflict):
        store.revise_plan(revised, base_revision=1, baseline_sha=BASE,
                          decision=review(), expected=view.version)


def test_blocked_task_and_rejected_task_gate_are_explained(store):
    verifying(store)
    store.record_gate("A", evidence(store, "FAIL"), expected=store.view().version)
    assert "gate:check:FAIL" in readiness.readiness(store.view())[0].reasons
    store.pause("A", runtime.BlockingReason(kind="EXTERNAL", detail="dependency unavailable"),
                expected=store.view().version)
    item = readiness.readiness(store.view())[0]
    assert not item.eligible and "EXTERNAL:dependency unavailable" in item.reasons
