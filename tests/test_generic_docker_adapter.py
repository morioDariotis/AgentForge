import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib import import_module
from threading import Event

import pytest

pytest.importorskip("pydantic")
generic = import_module("agentforge.generic_smoke")
adapter = import_module("agentforge.docker_adapter")
docker = import_module("agentforge.docker_backend")
bundle = import_module("agentforge.workspace_bundle")
IMAGE = "sha256:" + "1" * 64
ENDPOINT = "http://127.0.0.1:11434"


class FixtureBackend:
    def __init__(self, state):
        state.mkdir()
        self.state = state
        self.launches = 0
        self.export = bundle.encode(generic.EXPECTED)
        event = base64.b64encode(b'{"type":"step_finish","part":{}}')
        self.observation = docker.ProcessResult("EXITED", 0, stderr=b"AF03_EVENT " + event,
                                               process_state="COMPLETED")

    def discover(self):
        return True

    def supports_workspace_bundle(self, image):
        return image == IMAGE

    def supports_workspace_deletion(self, image, model):
        return True

    def toolchain(self, image):
        assert image == IMAGE
        return "2.4.3", "2" * 64

    def run_workspace(self, run_id, image, argv, *, identity, timeout, limit, cancel, persist, seed):
        self.launches += 1
        material = json.loads(seed)
        assert set(bundle.decode(json.dumps(material["files"]).encode())) == {"work/note.txt", "work/obsolete.txt"}
        assert "AGENTS.md" not in seed.decode()
        assert image == IMAGE and identity.model == "selected:9b"
        assert argv[1] == "/opt/agentforge/generic_workspace.py"
        assert (self.state / (run_id + ".consumed")).is_file()
        if self.observation.status != "EXITED" or self.observation.exit_code:
            (self.state / run_id).mkdir()
            (self.state / run_id / "workspace.json").write_text('{"resources_removed":true}', encoding="ascii")
            raise docker.DockerWriterFailure("fixture writer failed", self.observation)
        try:
            return {"evidence": persist(self.observation, self.export), "resources_removed": True}
        finally:
            (self.state / run_id).mkdir()
            (self.state / run_id / "workspace.json").write_text('{"resources_removed":true}', encoding="ascii")


@pytest.fixture
def ready(tmp_path, monkeypatch):
    backend = FixtureBackend(tmp_path / "docker")
    identity = adapter.LocalIdentity(endpoint=ENDPOINT, version="fixture", model="selected:9b", digest="3" * 64,
                                     size=1, context_length=8192)
    monkeypatch.setattr(adapter, "observe_identity", lambda *_: identity)
    service, gates, request, prompt = generic.build_fixture(tmp_path / "fixture", "selected:9b", ENDPOINT)
    executor = adapter.DockerAdapter(backend, service, gates)
    approved = executor.preview(request, prompt, IMAGE, datetime.now(UTC) + timedelta(minutes=5),
                                deletions=("work/obsolete.txt",))
    return backend, replace(executor, approved=approved, decision_digest=adapter.fingerprint(approved)), request, prompt


def test_generic_interface_checkpoint_and_independent_file_gate(ready):
    backend, executor, request, prompt = ready
    result = executor.run(request, prompt, lambda *_: None, Event())
    assert result.outcome == "EXITED" and result.claimed_paths == generic.WRITES
    state = executor.service.runtime.view().tasks[request.task_id]
    assert state.state == "VERIFYING" and state.candidate.sha != request.candidate.sha
    assert {key: gate.outcome for key, gate in state.gates.items()} == {
        "note": "PASS", "addition": "PASS", "deletion": "PASS",
    }
    assert (adapter.Path(request.owned.root) / "AGENTS.md").read_bytes() == generic.INITIAL["AGENTS.md"]
    assert executor.run(request, prompt, lambda *_: None, Event()).outcome == "PERMISSION_REQUIRED"
    assert backend.launches == 1


@pytest.mark.parametrize("mutate_preserved", [False, True])
def test_live_fixture_requires_exact_preservation(tmp_path, monkeypatch, mutate_preserved):
    backend = FixtureBackend(tmp_path / "docker")
    identity = adapter.LocalIdentity(endpoint=ENDPOINT, version="fixture", model="selected:9b", digest="3" * 64,
                                     size=1, context_length=8192)
    monkeypatch.setattr(adapter, "observe_identity", lambda *_: identity)
    service, gates, request, prompt = generic.build_fixture(tmp_path / "fixture", "selected:9b", ENDPOINT, preserve=True)
    backend.export = bundle.encode({**generic.EXPECTED,
                                   "work/obsolete.txt": b"changed" if mutate_preserved
                                   else generic.INITIAL["work/obsolete.txt"]})
    runner = adapter.DockerAdapter(backend, service, gates)
    approval = runner.preview(request, prompt, IMAGE, datetime.now(UTC) + timedelta(minutes=5))
    assert approval.deletions == () and set(request.scope) == set(generic.EXPECTED)
    result = replace(runner, approved=approval, decision_digest=adapter.fingerprint(approval)).run(
        request, prompt, lambda *_: None, Event(),
    )
    state = service.runtime.view().tasks[request.task_id]
    if mutate_preserved:
        assert result.outcome == "INFRA_ERROR" and not state.gates
    else:
        assert result.outcome == "EXITED"
        assert {gate_id: gate.outcome for gate_id, gate in state.gates.items()} == {
            "note": "PASS", "addition": "PASS", "preservation": "PASS", "protected": "PASS",
        }


def test_unverified_deletion_blocks_before_inference(ready, monkeypatch):
    backend, executor, request, prompt = ready
    monkeypatch.setattr(backend, "supports_workspace_deletion", lambda *_: False)
    result = executor.run(request, prompt, lambda *_: None, Event())
    assert result.outcome == "BLOCKED_EXTERNAL" and result.process == "not_started"
    assert backend.launches == 0
    assert not list(backend.state.glob("*.consumed"))
    assert executor.service.runtime.view().tasks[request.task_id].repairs == 0
    with pytest.raises(ValueError, match="Explicit deletion approval"):
        executor.preview(request, prompt, IMAGE, executor.approved.expires)


def test_generic_export_attaches_gate_failure_without_acceptance(ready):
    backend, executor, request, prompt = ready
    backend.export = bundle.encode({**generic.EXPECTED, "work/note.txt": b"wrong\n"})
    assert executor.run(request, prompt, lambda *_: None, Event()).outcome == "EXITED"
    state = executor.service.runtime.view()
    assert state.tasks[request.task_id].gates["note"].outcome == "FAIL"
    assert not state.is_accepted(request.task_id)


@pytest.mark.parametrize("extra", ["work/unapproved.txt", "AGENTS.md", "../escape"])
def test_rejected_export_never_touches_owned_checkout(ready, extra):
    backend, executor, request, prompt = ready
    files = {**generic.EXPECTED, extra: b"bad"}
    backend.export = json.dumps([[name, base64.b64encode(content).decode()] for name, content in files.items()]).encode()
    result = executor.run(request, prompt, lambda *_: None, Event())
    assert result.outcome == "INFRA_ERROR" and result.process == "completed"
    assert executor.service.worktrees.inspect(request.owned) == ()


def test_unauthorized_deletion_never_touches_owned_checkout(ready):
    backend, executor, request, prompt = ready
    backend.export = bundle.encode({"work/added.txt": b"added\n"})
    assert executor.run(request, prompt, lambda *_: None, Event()).outcome == "INFRA_ERROR"
    assert executor.service.worktrees.inspect(request.owned) == ()


def test_unavailable_model_blocks_before_launch(ready, monkeypatch):
    backend, executor, request, prompt = ready

    def unavailable(*_):
        raise adapter.RelayError("Local model unavailable")

    monkeypatch.setattr(adapter, "observe_identity", unavailable)
    assert executor.run(request, prompt, lambda *_: None, Event()).outcome == "BLOCKED_EXTERNAL"
    assert backend.launches == 0


@pytest.mark.parametrize("mismatch", ["approval", "snapshot", "dependencies", "composition", "cancel", "replay"])
def test_mismatched_request_and_cancel_refuse_before_launch(ready, mismatch):
    backend, executor, request, prompt = ready
    cancel = Event()
    if mismatch == "approval":
        executor = replace(executor, decision_digest="0" * 64)
    elif mismatch == "snapshot":
        request = request.model_copy(update={"candidate": request.candidate.model_copy(update={"sha": "9" * 40})})
    elif mismatch == "dependencies":
        request = request.model_copy(update={"dependencies": (("other", generic.runtime.DependencyAcceptance(
            candidate=request.candidate, event_version=1,
        )),)})
    elif mismatch == "composition":
        approval = executor.approved.model_copy(update={"composition_digest": "0" * 64})
        executor = replace(executor, approved=approval, decision_digest=adapter.fingerprint(approval))
    elif mismatch == "replay":
        (backend.state / (executor.approved.run_id + ".consumed")).touch()
    else:
        cancel.set()
    result = executor.run(request, prompt, lambda *_: None, cancel)
    assert result.outcome == ("CANCELLED" if mismatch == "cancel" else "PERMISSION_REQUIRED")
    assert backend.launches == 0


@pytest.mark.parametrize(("observation", "outcome"), [
    (docker.ProcessResult("EXITED", 1, process_state="COMPLETED"), "IMPLEMENTATION_FAILURE"),
    (docker.ProcessResult("INTERRUPTED", process_state="COMPLETED"), "CANCELLED"),
    (docker.ProcessResult("ERROR", process_state="UNCERTAIN"), "INFRA_ERROR"),
])
def test_writer_failure_never_exports_and_requires_fresh_attempt(ready, observation, outcome):
    backend, executor, request, prompt = ready
    backend.observation = observation
    result = executor.run(request, prompt, lambda *_: None, Event())
    assert result.outcome == outcome
    assert executor.service.worktrees.inspect(request.owned) == ()
    assert executor.run(request, prompt, lambda *_: None, Event()).outcome == "PERMISSION_REQUIRED"
    assert backend.launches == 1
    marker = executor.service.worktrees.directory / (adapter.Path(request.owned.root).name + ".docker-writer")
    assert marker.exists() == (observation.process_state == "UNCERTAIN")


@pytest.mark.parametrize("archive", [
    b" " * (bundle.MAX_BUNDLE + 1), b'[["a",""],["A",""]]', b'[["a",""],["a/b",""]]',
    b'[["a",""],["a",""]]', b'[["a",{"type":"symlink","target":"/etc/passwd"}]]',
])
def test_bundle_fails_closed_on_size_collision_and_nonfile_members(archive):
    with pytest.raises(ValueError):
        bundle.decode(archive)
