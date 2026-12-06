import json
import subprocess
from importlib import import_module

import pytest

from agentforge.cli import main
from agentforge.repository import initialize_repository

pytest.importorskip("pydantic")
app = import_module("agentforge.application")
runtime = import_module("agentforge.runtime")


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


def commit(root, message):
    git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", message)


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-b", "fixture")
    initialize_repository(root, confirmed=True)
    git(root, "add", ".agentforge")
    commit(root, "Portable fixture")
    return root


def make_plan(tmp_path):
    plan = tmp_path / "typed-plan.json"
    first = {
        "id": "A", "title": "First", "milestone": "M", "objective": "Verify first", "spec": "docs/spec.md",
        "depends_on": [], "scope": ["docs"], "acceptance": ["Independent review"],
        "gates": [{"id": "manual", "type": "manual"}],
    }
    second = first | {"id": "B", "depends_on": ["A"]}
    plan.write_text(json.dumps({
        "schema_version": 1, "revision": 1, "milestones": [{"id": "M"}], "tasks": [first, second],
    }), encoding="utf-8")
    return plan


def test_synthetic_project_end_to_end(project, tmp_path, capsys):
    def cli(*args, expected=0):
        assert main(["--repo", str(project), *map(str, args)]) == expected
        out = capsys.readouterr()
        return json.loads(out.out) if expected == 0 else out.err

    plan = make_plan(tmp_path)
    config_path = project / ".agentforge/project.toml"
    portable_path = project / ".agentforge/plan.json"
    original_config, original_plan = config_path.read_bytes(), portable_path.read_bytes()
    database = project / ".agentforge/runtime/runtime.sqlite"
    assert "not initialized" in cli("status", expected=2)
    assert "requires --confirm" in cli("runtime", "init", expected=2)
    assert cli("plan", "import", plan)["tasks"] == 2
    assert not database.parent.exists()
    assert cli("runtime", "init", "--confirm", "--plan", plan)["revision"] == 1
    assert cli("plan", "--runtime")["plan"]["revision"] == 1
    assert cli("next") == {"next": None}

    store = runtime.RuntimeStore(database)
    decision = runtime.Review(reviewer="independent reviewer", reference="fixture:review")
    baseline = git(project, "rev-parse", "HEAD")
    binding = runtime.Candidate(sha="b" * 40, baseline_sha=baseline, plan_revision=1)
    for task in ("A", "B"):
        store.approve(task, decision, expected=store.view().version)
    assert cli("next") == {"next": "A"}
    store.ready("A", expected=store.view().version)
    store.start("A", "synthetic-attempt", expected=store.view().version)
    attempt_version = store.view().version
    store.finish("A", runtime.Attempt(id="synthetic-attempt", outcome="EXITED", exit_code=0),
                 candidate=binding, expected=store.view().version, attempt_version=attempt_version)
    gate = store.view().task("A").gates[0]
    store.record_gate("A", runtime.GateEvidence(
        gate_id=gate.id, candidate=binding, definition_digest=runtime.gate_digest(gate),
        outcome="PASS", reference="fixture:gate", attempt_version=attempt_version,
    ), expected=store.view().version)
    store.request_review("A", expected=store.view().version)
    store.accept("A", binding, decision, expected=store.view().version, attempt_version=attempt_version)
    assert cli("next") == {"next": "B"}
    assert cli("status")["milestones"][0]["required_execution"] == {"completed": 1, "total": 2}

    export = tmp_path / "export.json"
    assert cli("plan", "export", "--out", export) == {"exported": str(export)}
    assert "exists" in cli("plan", "export", "--out", export, expected=2).lower()
    assert "portable plan" in cli("plan", "export", "--out", portable_path, expected=2)
    revised = json.loads(export.read_text(encoding="utf-8"))
    revised["revision"] = 2
    revised["tasks"][1]["objective"] = "Review revised task"
    proposal = tmp_path / "proposal.json"
    proposal.write_text(json.dumps({
        "id": "P1", "baseline_sha": baseline, "base_revision": 1, "plan": revised,
    }), encoding="utf-8")
    preview = cli("proposal", "preview", proposal)
    assert preview["tasks"]["changed"] == ["B"]
    apply = ("proposal", "apply", proposal, "--reviewer", decision.reviewer, "--evidence", decision.reference)
    assert "requires --confirm" in cli(*apply, "--digest", preview["digest"], expected=2)
    assert "differs" in cli(*apply, "--confirm", "--digest", "0" * 64, expected=2)
    assert cli(*apply, "--confirm", "--digest", preview["digest"])["revision"] == 2
    assert "does not match" in cli(*apply, "--confirm", "--digest", preview["digest"], expected=2)

    reopened = runtime.RuntimeStore(database)
    assert reopened.view().tasks["A"].state == "STALE"
    events = reopened.events()
    assert events[-1][1] == "revise_plan"
    assert (events[-1][2].proposal_id, events[-1][2].proposal_digest) == ("P1", preview["digest"])
    assert any(event.tasks.get("A") and event.tasks["A"].acceptance for _, _, event in events)
    assert config_path.read_bytes() == original_config
    assert portable_path.read_bytes() == original_plan


def test_proposals_validate_graph_and_repository_baseline(project):
    service = app.ProjectRuntime(project)
    view = service.initialize(confirmed=True)
    payload = view.plan.model_dump()
    payload["revision"] = 2
    original = {
        "id": "P2", "baseline_sha": view.baseline_sha,
        "base_revision": 1, "plan": payload,
    }
    with pytest.raises(ValueError, match="Extra inputs"):
        app.Proposal.model_validate(original | {"policy": {"allow_network": True}})
    payload["tasks"][0]["depends_on"] = ["missing"]
    with pytest.raises(ValueError, match="Missing dependency"):
        app.Proposal.model_validate(original)
    payload["tasks"][0]["depends_on"] = []
    proposal = app.Proposal.model_validate(original)
    commit(project, "Move the fixture baseline")
    with pytest.raises(runtime.Conflict, match="HEAD differs"):
        service.preview(proposal)
    assert service.view().plan.revision == 1


def test_read_only_projects_never_initialize_runtime(project):
    service = app.ProjectRuntime(project)
    with pytest.raises(runtime.RuntimeError, match="not initialized"):
        service.next()
    with pytest.raises(runtime.RuntimeError, match="not initialized"):
        service.export()
    assert not service.directory.exists()


def test_runtime_cannot_use_configured_plan_path(project, tmp_path):
    config = project / ".agentforge/project.toml"
    config.write_text(
        'schema_version = 1\nproject_id = "fixture"\nplan = ".agentforge/runtime/runtime.sqlite"\n',
        encoding="utf-8",
    )
    service = app.ProjectRuntime(project)
    with pytest.raises(runtime.RuntimeError, match="overlaps"):
        service.initialize(confirmed=True, plan=app.import_plan(make_plan(tmp_path)))
    assert not service.directory.exists()
