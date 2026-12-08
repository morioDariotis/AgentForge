import json
import time
from hashlib import sha256
from importlib import import_module
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
settings = import_module("agentforge.workspace_settings")
pytest.importorskip("PySide6")
desktop = import_module("agentforge.desktop")
widgets = import_module("PySide6.QtWidgets")


@pytest.fixture(scope="module")
def application():
    return widgets.QApplication.instance() or widgets.QApplication(["Workspace tests", "-platform", "offscreen"])


def wait(application, condition):
    deadline = time.monotonic() + 30
    while not condition() and time.monotonic() < deadline:
        application.processEvents()
        time.sleep(0.01)
    assert condition()


@pytest.fixture
def environment(tmp_path, monkeypatch):
    binary = tmp_path / "docker.exe"
    binary.write_bytes(b"fixture")
    tool = settings.Tool.inspect(str(binary))
    monkeypatch.setattr(settings, "_discover_tool", lambda _: tool)
    image = settings.CodingImage(id="sha256:" + "1" * 64, description="Fixture image",
                                 opencode="2.4.3", binary_digest="2" * 64)
    return settings.Environment(git=tool, docker=tool, ollama_version="0.40.18", models=("fixture:9b",), coding=(image,))


def button(window, name):
    return next(widget for widget in window.findChildren(widgets.QPushButton) if widget.text() == name)


@pytest.fixture
def controlled_backend(monkeypatch, environment):
    adapter = import_module("agentforge.docker_adapter")
    engine = import_module("agentforge.gate_engine")
    cli = import_module("agentforge.scheduler_cli")
    lab = import_module("agentforge.laboratory")
    codec = import_module("agentforge.workspace_bundle")
    identity = lab.LocalIdentity(endpoint=lab.ENDPOINT, model="fixture:9b", digest="a" * 64, version="fixture",
                                 size=1, context_length=8192)
    monkeypatch.setattr(adapter, "observe_identity", lambda *_: identity)
    output = []

    class ControlledDocker(cli.DockerBackend):
        def discover(self):
            return True

        def supports_workspace_bundle(self, image):
            return image == environment.coding[0].id

        def toolchain(self, image):
            return "2.4.3", "2" * 64

        def run_workspace(self, run_id, image, argv, *, identity, timeout, limit, cancel, persist, seed, progress):
            assert (self.state / (run_id + ".consumed")).is_file()
            material = json.loads(seed)
            path, = material["writes"]
            payload = codec.decode(json.dumps(material["files"]).encode())
            payload[path] = output.pop(0)
            row = base64.b64encode(b'{"type":"step_finish","part":{}}')
            observation = engine.ProcessResult("EXITED", 0, stderr=b"AF03_EVENT " + row, process_state="COMPLETED")
            return {"evidence": persist(observation, codec.encode(payload)), "resources_removed": True}

    monkeypatch.setattr(cli, "DockerBackend", ControlledDocker)
    return output


def test_result_branch_authenticates_receipt_and_does_not_move_checkout(
    tmp_path, environment, controlled_backend,
):
    guided = import_module("agentforge.guided_experiment")
    integration = import_module("agentforge.result_integration")
    cli = import_module("agentforge.scheduler_cli")
    reviewed = settings.DesktopSettings(
        operator="Fixture operator", projects=str(tmp_path / "experiments"), controls=str(tmp_path / "controls"),
        git=environment.git, docker=environment.docker, ollama=None, ollama_version=environment.ollama_version,
        coding=environment.coding[0], chain=environment.models,
    )
    saved = settings.SettingsStore(tmp_path / "state").save(
        reviewed, settings.fingerprint(reviewed), reviewed.decision("environment"), environment,
    )
    experiment = guided.Experiment(name="Fixture experiment", objective="Revise the note", environment=saved.digest)
    root, config = guided.setup_experiment(experiment, reviewed, settings.fingerprint(experiment),
                                           guided.ExperimentDecisions.for_environment(reviewed))
    service = cli.load_scheduler(root, config)
    preview = service.prepare("step")
    controlled_backend.append(b"after\n")
    result = service.run(preview.id, digest=settings.fingerprint(preview.approval))
    with pytest.raises(ValueError, match="Settle"):
        integration.preview_integration(service, result.id)
    service.review(result.id, ticket=service.review(result.id), decision=reviewed.decision("acceptance"))
    plan = integration.preview_integration(service, result.id)
    assert plan.target_sha is None and plan.paths == ("note.txt",)
    with pytest.raises(ValueError, match="approval"):
        integration.integrate_result(service, plan, "0" * 64, reviewed.decision("integration"))
    start = service.runtime.view().baseline_sha
    (root / "note.txt").write_bytes(b"dirty\n")
    with pytest.raises(ValueError, match="cleanliness"):
        integration.integrate_result(service, plan, settings.fingerprint(plan), reviewed.decision("integration"))
    (root / "note.txt").write_bytes(b"before\n")
    persisted = integration.integrate_result(service, plan, settings.fingerprint(plan), reviewed.decision("integration"))
    assert persisted == plan.candidate == result.candidate.sha
    git = service.worktrees._git
    assert git(root, "rev-parse", "HEAD").stdout.decode().strip() == start
    assert git(root, "rev-parse", plan.target).stdout.decode().strip() == persisted
    assert (root / "note.txt").read_bytes() == b"before\n" and service.runtime.view().baseline_sha == start
    assert list((service.evidence.directory.parent / "integrations").glob("*.completed"))
    with pytest.raises(ValueError, match="already exists"):
        integration.preview_integration(service, result.id)


def test_setup_reviews_and_restores_settings(application, tmp_path, monkeypatch, environment):
    state = tmp_path / "desktop"
    state.mkdir()
    window = desktop.Desktop(tmp_path, None, local_state=state, environment_discovery=lambda _: environment)
    window.operator.setText("Fixture operator")
    button(window, "Review and save settings").click()
    assert "inventory" in window.environment_status.toPlainText()
    assert window.operator.text() == "Fixture operator"
    button(window, "Check installed tools and local inventory").click()
    wait(application, lambda: window.environment is environment)
    window.projects_directory.setText("relative")
    button(window, "Review and save settings").click()
    assert "absolute" in window.environment_status.toPlainText()
    assert window.projects_directory.text() == "relative"
    window.projects_directory.setText(str(tmp_path / "Experiments"))
    confirmations = []
    monkeypatch.setattr(window, "_confirm", lambda title, detail: confirmations.append((title, detail)) or True)
    button(window, "Review and save settings").click()
    wait(application, lambda: window.settings is not None)
    assert len(confirmations) == 1 and environment.coding[0].id in confirmations[0][1]
    saved = window.settings
    assert Path(saved.settings.controls).is_dir() and Path(saved.settings.projects).is_dir()
    assert saved.settings.decision("plan") != saved.settings.decision("plan")
    window.close()
    reopened = desktop.Desktop(tmp_path, None, local_state=state)
    assert reopened.settings == saved
    assert reopened.operator.text() == "Fixture operator" and reopened.default_chain.text() == "fixture:9b"
    reopened.close()


def test_setup_changed_digest_and_unsupported_image(application, tmp_path, monkeypatch, environment):
    state = tmp_path / "desktop"
    state.mkdir()
    window = desktop.Desktop(tmp_path, None, local_state=state, environment_discovery=lambda _: environment)
    window.operator.setText("Fixture operator")
    window._show_environment(environment.model_copy(update={"coding": ()}))
    window.save_environment()
    assert "supported coding image" in window.environment_status.toPlainText()
    window._show_environment(environment)

    def change_identity(*_):
        window.operator.setText("Different operator")
        return True

    monkeypatch.setattr(window, "_confirm", change_identity)
    window.save_environment()
    assert "changed while reviewing" in window.environment_status.toPlainText()
    assert not window.settings_store.path.exists()
    window.close()


def test_experiment_wizard_preserves_input_and_approves_exact_setup(application, tmp_path, monkeypatch, environment):
    state = tmp_path / "desktop"
    state.mkdir()
    window = desktop.Desktop(tmp_path, None, local_state=state, environment_discovery=lambda _: environment)
    window.operator.setText("Fixture operator")
    window._show_environment(environment)
    monkeypatch.setattr(window, "_confirm", lambda *_: True)
    window.save_environment()
    wait(application, lambda: window.settings is not None)
    monkeypatch.setattr(window, "_service_job", lambda *args: None)
    button(window, "New experiment").click()
    dialog = window.experiment_dialog
    dialog.path.setText("../outside.txt")
    dialog.expected.setPlainText("reviewed")
    button(dialog, "Review agents").click()
    assert "project-relative" in dialog.message.text()
    assert dialog.expected.toPlainText() == "reviewed"
    dialog.path.setText("work/note.txt")
    dialog.newline.setCurrentText("CRLF")
    button(dialog, "Review agents").click()
    button(dialog, "Review setup").click()
    assert sha256(b"reviewed\r\n").hexdigest() in dialog.summary.toPlainText()
    button(dialog, "Approve experiment setup").click()
    wait(application, lambda: not window.jobs)
    assert window.experiment_dialog is None, window.events.toPlainText()
    root, config = window._paths()
    cli = import_module("agentforge.scheduler_cli")
    service = cli.load_scheduler(root, config)
    view = service.runtime.view()
    item = view.tasks["LAB.01"]
    approved = service._approval(view, "LAB.01")
    assert item.state == "READY" and (root / "work/note.txt").read_bytes() == b"before\r\n"
    assert approved.gates[0].sha256 == sha256(b"reviewed\r\n").hexdigest()
    grant, = {grant.decision_ref for profile in service.schedule.task_profiles["LAB.01"].profiles.values()
              for grant in profile.approvals}
    plan = next(data.decision.reference for _, _, data in service.runtime.events() if data.revision == 2)
    assert len({grant, plan, approved.decision.reference, item.approval.reference}) == 4
    window.close()


@pytest.mark.parametrize(
    ("content", "finish", "label"),
    [(None, "stop", "Empty answer"), ("partial result", "length", "Answer truncated"),
     ("complete result", "stop", "Completed")],
)
def test_playground_displays_verified_finish_and_never_persists_content(
    application, tmp_path, monkeypatch, content, finish, label,
):
    lab = import_module("agentforge.laboratory")
    identity = lab.LocalIdentity(endpoint=lab.ENDPOINT, model="fixture", digest="a" * 64, version="fixture",
                                 size=1, context_length=4096)

    def relay(endpoint, model, method, path, body, *, timeout, cancel, start, write):
        assert json.loads(body)["max_tokens"] == 127 and timeout == 14
        start("application/json")
        response = {"model": model, "choices": [{"finish_reason": finish,
                    "message": {"role": "assistant", "content": content, "reasoning": "private reasoning"}}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": None}}
        write(json.dumps(response).encode())

    monkeypatch.setattr(lab, "relay_chat", relay)
    window = desktop.Desktop(tmp_path, None, local_state=tmp_path / "desktop")
    window.laboratory = lab.Laboratory(tmp_path / "history", identify=lambda *_: identity)
    window.lab_models.addItem("fixture")
    window.lab_prompt.setPlainText("question to retain only on screen")
    window.lab_tokens.setValue(127)
    window.lab_timeout.setValue(14)
    monkeypatch.setattr(window, "_confirm", lambda *_: True)
    button(window, "Preview local chat").click()
    wait(application, lambda: not window.jobs)
    displayed = window.lab_result.toPlainText()
    assert label in displayed and f"Finish reason: {finish}" in displayed and "2 / Unknown" in displayed
    records = window.laboratory.history()
    assert len(records) == 1
    assert "private reasoning" not in displayed + repr(records) and "question" not in repr(records)
    if content:
        assert content in displayed and content not in repr(records)
    window.close()
import base64
