from importlib import import_module

import pytest

pytest.importorskip("pydantic")
workspace = import_module("agentforge.project_workspace")
application = import_module("agentforge.application")
portable = import_module("agentforge.portable")
runtime = import_module("agentforge.runtime")
spec = import_module("agentforge.gate_spec")


def test_disposable_library_and_typed_plan_approval(tmp_path):
    root = workspace.disposable(tmp_path)
    project = application.ProjectRuntime(root)
    original = project.view()
    before = (root / ".agentforge/plan.json").read_bytes()
    decision = runtime.Review(reviewer="Fixture operator", reference="reviewed proposal")
    library = workspace.ProjectLibrary(tmp_path / "library")
    assert library.remember(root, None) == workspace.ProjectLibrary(tmp_path / "library").entries()
    milestone = workspace.draft(project, portable.Milestone(id="LAB", title="Laboratory"))
    project.apply(milestone, confirmed=True, digest=project.preview(milestone)["digest"], decision=decision)

    def task(name, dependencies):
        return portable.Task(id=name, title=name, milestone="LAB", spec="AGENTS.md", objective="Update note",
                             acceptance=["Expected bytes"], scope=["note.txt"], depends_on=dependencies,
                             gates=workspace.gate_declarations("File digest"))

    for name, dependencies in (("T1", []), ("T2", ["T1"])):
        proposal = workspace.draft(project, task(name, dependencies))
        project.apply(proposal, confirmed=True, digest=project.preview(proposal)["digest"], decision=decision)
    assert project.view().plan.revision == original.plan.revision + 3
    order = project.view().plan.dependency_order()
    assert order.index("T1") < order.index("T2")
    assert (root / ".agentforge/plan.json").read_bytes() == before
    with pytest.raises(ValueError):
        workspace.draft(project, task("T1", ["T2"]))
    with pytest.raises(spec.GateError, match="unsupported"):
        blocked = portable.Task.model_validate(task("blocked", []).model_dump() | {
            "gates": [{"id": "shell", "type": "command", "argv": ["arbitrary"]}],
        })
        proposal = workspace.draft(project, blocked)
        project.apply(proposal, confirmed=True, digest=project.preview(proposal)["digest"], decision=decision)
        exe = tmp_path / "docker.exe"
        exe.write_bytes(b"fixture")
        controls = tmp_path / "controls"
        controls.mkdir()
        workspace.configure(project, "blocked", {"docker": str(exe), "coding": "sha256:" + "1" * 64},
                            decision, controls / "scheduler.json")
    assert not (controls / "scheduler.json").exists()
    from hashlib import sha256

    configure = import_module("agentforge.scheduler_cli")
    destination = controls / "scheduler.json"
    values = {"docker": str(exe), "coding": "sha256:" + "1" * 64, "file": "note.txt",
              "hash": sha256(b"after\n").hexdigest(), "models": "fixture-local"}
    workspace.configure(project, "T1", values, decision, destination)
    service = configure.load_scheduler(root, destination)
    approval = service._approval(service.runtime.view(), "T1")
    assert approval.scope == ("note.txt",) and approval.gates[0].sha256 == values["hash"]
    assert service.runtime.view().tasks["T1"].approval is None
