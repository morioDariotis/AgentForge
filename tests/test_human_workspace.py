import base64
import json
import os
import time
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from threading import Event

import pytest

pytest.importorskip("pydantic")
settings = import_module("agentforge.workspace_settings")
pytest.importorskip("PySide6")
desktop = import_module("agentforge.desktop")
widgets = import_module("PySide6.QtWidgets")


@pytest.fixture(scope="module")
def application():
    app = widgets.QApplication.instance() or widgets.QApplication(["Workspace tests", "-platform", "offscreen"])
    if os.environ.get("AF042_SCREENSHOTS") and os.name == "nt":
        gui = import_module("PySide6.QtGui")
        installed = gui.QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts" / "segoeui.ttf"))
        assert installed >= 0
        app.setFont(gui.QFont(gui.QFontDatabase.applicationFontFamilies(installed)[0], 10))
    return app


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
    git = settings.Tool.inspect(str(Path(settings.shutil.which("git")).resolve(strict=True)))
    monkeypatch.setattr(settings, "_discover_tool", lambda name: git if name == "git" else tool)
    image = settings.CodingImage(id="sha256:" + "1" * 64, description="Fixture image",
                                 opencode="2.4.3", binary_digest="2" * 64)
    return settings.Environment(git=git, docker=tool, ollama_version="0.40.18", models=("fixture:9b",), coding=(image,))


def button(window, name):
    return next(widget for widget in window.findChildren(widgets.QPushButton) if widget.text() == name)


def capture(application, widget, name):
    directory = os.environ.get("AF042_SCREENSHOTS")
    if directory:
        application.processEvents()
        assert widget.isVisible()
        assert widget.grab().save(str(Path(directory) / f"AF04.2-{name}.png"))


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
            instruction = output.pop(0)
            payload[path] = instruction() if callable(instruction) else instruction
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
    manifest = service.evidence.directory / result.receipts[0].id / "manifest"
    original = manifest.read_bytes()
    manifest.write_bytes(original + b"\n")
    try:
        with pytest.raises(ValueError, match="authentication"):
            integration.preview_integration(service, result.id)
    finally:
        manifest.write_bytes(original)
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
    assert (service.evidence.directory.parent / "integrations" / f"{result.id}.done").read_text().strip() == persisted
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
    if finish == "length" and os.environ.get("AF042_SCREENSHOTS"):
        window.resize(1280, 800)
        window.show()
        window._navigate("Laboratory")
        capture(application, window, "laboratory")
    window.close()


def test_desktop_experiment_repair_acceptance_integration_and_reopen(
    application, tmp_path, monkeypatch, environment, controlled_backend,
):
    state = tmp_path / "desktop"
    state.mkdir()
    window = desktop.Desktop(tmp_path, None, local_state=state, environment_discovery=lambda _: environment)
    window.resize(1280, 800)
    window.show()
    capture(application, window, "home")
    button(window, "Set up local environment").click()
    window.operator.setText("Fixture operator")
    button(window, "Check installed tools and local inventory").click()
    wait(application, lambda: not window.jobs)
    capture(application, window, "environment")
    confirmations = []
    monkeypatch.setattr(window, "_confirm", lambda title, detail: confirmations.append((title, detail)) or True)
    button(window, "Review and save settings").click()
    wait(application, lambda: window.settings is not None)
    confirmations.clear()
    window._navigate("Home")
    button(window, "New experiment").click()
    dialog = window.experiment_dialog
    button(dialog, "Review agents").click()
    button(dialog, "Review setup").click()
    capture(application, dialog, "wizard")
    button(dialog, "Approve experiment setup").click()
    wait(application, lambda: not window.jobs)
    assert window.preview is not None and window.preview.stage == "prepared", window.events.toPlainText()
    root, config = window._paths()
    cli = import_module("agentforge.scheduler_cli")
    service = cli.load_scheduler(root, config)
    first = window.preview
    assert "after" in json.loads(first.prompt)["acceptance"][0]
    original_settings = window.settings
    changed = original_settings.settings.model_copy(update={"operator": "Changed operator"})
    stored = original_settings.model_copy(update={"settings": changed, "digest": settings.fingerprint(changed)})
    window.settings_store.path.write_text(stored.model_dump_json(), encoding="utf-8")
    button(window, "Approve and start this attempt").click()
    wait(application, lambda: not window.jobs)
    assert "Settings changed" in window.events.toPlainText()
    assert service.attempt_record(first.id).stage == "prepared"
    window.settings_store.path.write_text(original_settings.model_dump_json(), encoding="utf-8")
    confirmations.clear()
    entered, release = Event(), Event()

    def fail_gate():
        entered.set()
        assert release.wait(25)
        return b"wrong\n"

    controlled_backend.extend((fail_gate, b"after\n"))
    try:
        button(window, "Approve and start this attempt").click()
        wait(application, entered.is_set)
        assert not window.repository.isEnabled()
        window.update_elapsed()
        capture(application, window, "execution")
    finally:
        release.set()
    wait(application, lambda: not window.jobs)
    failed = window.preview
    assert failed.classification == "candidate_failure"
    assert service.evidence.read(failed.receipts[0]).outcome == "FAIL"
    button(window, "Review repair preview").click()
    wait(application, lambda: not window.jobs)
    assert window.preview.id != failed.id and window.preview.request.candidate == failed.candidate
    assert any("FAIL" in excerpt["text"] and failed.receipts[0].digest in excerpt["source"]
               for excerpt in json.loads(window.preview.prompt)["context"] if excerpt["origin"] == "log")
    button(window, "Approve and start this attempt").click()
    wait(application, lambda: not window.jobs)
    result = window.preview
    assert result.classification == "verification_passed"
    assert service.evidence.read(result.receipts[0]).outcome == "PASS"
    assert "+after" in window.result_diff.toPlainText()
    button(window, "Review and accept candidate").click()
    wait(application, lambda: not window.jobs)
    assert service.runtime.view().is_accepted("LAB.01")
    capture(application, window, "accepted")
    button(window, "Preview local result branch").click()
    wait(application, lambda: not window.jobs)
    assert f"af-result/{result.candidate.sha}" in window.result_summary.text()
    assert service.worktrees._git(root, "rev-parse", "HEAD").stdout.decode().strip() == result.candidate.baseline_sha
    assert [title for title, _ in confirmations] == [
        "Approve exact local execution", "Review repair snapshot", "Approve exact local execution",
        "Record independent acceptance", "Create local result branch",
    ]
    window.close()
    reopen = desktop.Desktop(root, config, local_state=state)
    wait(application, lambda: not reopen.jobs)
    assert reopen.snapshot["current"].id == result.id
    assert {attempt["run"] for attempt in reopen.snapshot["history"]} == {failed.id, result.id}
    reopen.show_evidence()
    wait(application, lambda: not reopen.jobs)
    assert "PASS" in reopen.gate_details.toPlainText()
    reopen.close()


def test_project_forms_configure_dependent_tasks_without_replacing_evidence(
    application, tmp_path, monkeypatch, environment, controlled_backend,
):
    workspace = import_module("agentforge.project_workspace")
    integration = import_module("agentforge.result_integration")
    cli = import_module("agentforge.scheduler_cli")
    root = workspace.disposable(tmp_path)
    state = tmp_path / "desktop"
    state.mkdir()
    window = desktop.Desktop(root, None, local_state=state, environment_discovery=lambda _: environment)
    monkeypatch.setattr(window, "_confirm", lambda *_: True)
    window.operator.setText("Fixture operator")
    window._show_environment(environment)
    window.save_environment()
    wait(application, lambda: window.settings is not None)
    expected = {"T1": ("note.txt", "", b"first\n"), "T2": ("added.txt", "T1", b"second\n")}
    selection = "T1"

    def fields(title, labels):
        path, dependency, desired = expected[selection]
        if title == "Draft task":
            return {"id": selection, "milestone": "START", "title": selection, "objective": f"Set {path} contents",
                    "spec": "AGENTS.md", "depends_on": dependency, "scope": path, "acceptance": "Exact approved bytes",
                    "style": "File digest"}
        values = {key: choice for key, _, choice in labels}
        return {**values, "task": selection, "file": path, "hash": sha256(desired).hexdigest(),
                "reads": "note.txt" if dependency else ""}

    monkeypatch.setattr(window, "_fields", fields)
    for selection in expected:
        button(window, "Draft task").click()
        wait(application, lambda: not window.jobs)
    first = None
    controls = None
    for selection in expected:
        button(window, "Create scheduler configuration").click()
        wait(application, lambda: not window.jobs)
        _, config = window._paths()
        service = cli.load_scheduler(root, config)
        if controls is None:
            controls = service.evidence.directory
        assert service.evidence.directory == controls
        window.milestones.setCurrentText("START")
        window.tasks.selectRow(next(i for i in range(window.tasks.rowCount())
                                    if window.tasks.item(i, 0).text() == selection))
        button(window, "Approve selected task").click()
        wait(application, lambda: not window.jobs)
        window.mode.setCurrentIndex(window.mode.findData("step"))
        button(window, "Preview").click()
        wait(application, lambda: not window.jobs)
        request = window.preview.request
        assert request.task_id == selection
        writes = [item.grant.scope for item in request.profile.approvals if item.grant.capability == "repository_write"]
        assert writes == [expected[selection][0]]
        if first:
            assert request.candidate == first.candidate
            assert service.evidence.read(first.receipts[0]).outcome == "PASS"
        controlled_backend.append(expected[selection][2])
        button(window, "Approve preview").click()
        button(window, "Start").click()
        wait(application, lambda: not window.jobs)
        assert window.preview.classification == "verification_passed"
        button(window, "Review and accept candidate").click()
        wait(application, lambda: not window.jobs)
        assert service.runtime.view().is_accepted(selection)
        if first is None:
            first = window.preview
    assert integration.preview_integration(service, window.preview.id).paths == ("added.txt", "note.txt")
    window.close()
