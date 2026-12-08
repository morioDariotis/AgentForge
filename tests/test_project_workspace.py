import base64
import json
from hashlib import sha256
from importlib import import_module

import pytest

pytest.importorskip("pydantic")
workspace = import_module("agentforge.project_workspace")
application = import_module("agentforge.application")
portable = import_module("agentforge.portable")
runtime = import_module("agentforge.runtime")
spec = import_module("agentforge.gate_spec")
adapter = import_module("agentforge.docker_adapter")
codec = import_module("agentforge.workspace_bundle")
cli = import_module("agentforge.scheduler_cli")
engine = import_module("agentforge.gate_engine")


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


def test_two_configured_tasks_share_authenticated_history_and_exact_scope(tmp_path, monkeypatch):
    root = workspace.disposable(tmp_path)
    project = application.ProjectRuntime(root)
    decision = runtime.Review(reviewer="Fixture operator", reference="reviewed task")
    independent = runtime.Review(reviewer="Independent fixture reviewer", reference="checked receipt")
    for task_id, path, dependencies in (("T1", "note.txt", []), ("T2", "result.txt", ["T1"])):
        task = portable.Task(id=task_id, title=task_id, milestone="START", spec="AGENTS.md", objective="Update fixture",
                             acceptance=["Expected bytes"], scope=[path], depends_on=dependencies,
                             gates=workspace.gate_declarations("File digest"))
        proposal = workspace.draft(project, task)
        project.apply(proposal, confirmed=True, digest=project.preview(proposal)["digest"], decision=decision)

    image = "sha256:" + "1" * 64
    identity = adapter.LocalIdentity(endpoint=workspace.ENDPOINT, version="fixture", model="selected:9b",
                                     digest="a" * 64, size=1, context_length=8192)
    monkeypatch.setattr(adapter, "observe_identity", lambda *_: identity)

    class ControlledDocker(workspace.DockerBackend):
        def discover(self):
            return True

        def supports_workspace_bundle(self, selected):
            return selected == image

        def toolchain(self, selected):
            return "2.4.3", "b" * 64

        def run_workspace(self, run_id, selected, argv, *, identity, timeout, limit, cancel, persist, seed, progress):
            assert (self.state / (run_id + ".consumed")).is_file()
            material = json.loads(seed)
            path, = material["writes"]
            payload = codec.decode(json.dumps(material["files"]).encode())
            assert payload == {"note.txt": b"before\n" if path == "note.txt" else b"first\n"}
            payload[path] = b"first\n" if path == "note.txt" else b"second\n"
            row = base64.b64encode(b'{"type":"step_finish","part":{}}')
            observation = engine.ProcessResult("EXITED", 0, stderr=b"AF03_EVENT " + row, process_state="COMPLETED")
            return {"evidence": persist(observation, codec.encode(payload)), "resources_removed": True}

    monkeypatch.setattr(cli, "DockerBackend", ControlledDocker)
    controls = tmp_path / "controls"
    controls.mkdir()
    exe = tmp_path / "docker.exe"
    exe.write_bytes(b"fixture")
    destination = controls / "scheduler.json"
    shared = {"docker": str(exe), "coding": image, "models": "selected:9b"}
    workspace.configure(project, "T1", shared | {"file": "note.txt", "hash": sha256(b"first\n").hexdigest()},
                        decision, destination)
    service = cli.load_scheduler(root, destination)
    service.authorize_task("T1", decision)
    preview = service.prepare("step")
    first = service.run(preview.id, digest=spec.fingerprint(preview.approval))
    service.review(first.id, ticket=service.review(first.id), decision=independent)
    key_path = service.evidence.directory.parent / "evidence.key"
    key_identity = key_path.stat()
    accepted = service.runtime.view().tasks["T1"].acceptance
    with pytest.raises(spec.GateError, match="accepted task configuration"):
        workspace.configure(project, "T1", shared | {"file": "note.txt", "hash": "1" * 64}, decision, destination)
    workspace.configure(project, "T2", shared | {"file": "result.txt", "reads": "note.txt",
                                                  "hash": sha256(b"second\n").hexdigest()}, decision, destination)
    reopened = cli.load_scheduler(root, destination)
    assert reopened.evidence.directory == service.evidence.directory
    assert key_path.stat().st_ino == key_identity.st_ino and key_path.stat().st_mtime_ns == key_identity.st_mtime_ns
    assert reopened.evidence.read(first.receipts[0]).outcome == "PASS"
    assert reopened.runtime.view().tasks["T1"].acceptance == accepted
    assert reopened._binding("T1") == service._binding("T1")
    reopened.authorize_task("T2", decision)
    preview = reopened.prepare("step")
    assert preview.request.candidate == first.candidate
    assert dict(preview.request.dependencies)["T1"].event_version == accepted.event_version
    second = reopened.run(preview.id, digest=spec.fingerprint(preview.approval))
    reopened.review(second.id, ticket=reopened.review(second.id), decision=independent)
    assert reopened.runtime.view().is_accepted("T2")
