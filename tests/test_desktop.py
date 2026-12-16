import base64
import json
import time
from importlib import import_module
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

pytest.importorskip("pydantic")
agents = import_module("agentforge.agents")
pytest.importorskip("PySide6")
desktop = import_module("agentforge.desktop")
widgets = import_module("PySide6.QtWidgets")


@pytest.fixture(scope="module")
def application():
    return widgets.QApplication.instance() or widgets.QApplication(["AgentForge test", "-platform", "offscreen"])


def wait(application, condition):
    deadline = time.monotonic() + 5
    while not condition() and time.monotonic() < deadline:
        application.processEvents()
        time.sleep(0.01)
    assert condition()


def test_worker_events_and_completion_are_delivered_on_gui_thread(application, tmp_path):
    window = desktop.Desktop(tmp_path, None)
    window.show()
    release = Event()
    started = Event()
    thread_ids = []
    result = []

    def operation(emit):
        thread_ids.append(get_ident())
        emit(agents.AgentEvent(sequence=1, kind="progress", text="working"))
        started.set()
        assert release.wait(5)
        return "settled"

    def done(value):
        thread_ids.append(get_ident())
        result.append(value)

    try:
        window._job(operation, done)
        wait(application, lambda: started.is_set() and "working" in window.events.toPlainText())
        assert result == []
        release.set()
        wait(application, lambda: bool(result))
        assert result == ["settled"]
        assert thread_ids[0] != get_ident() and thread_ids[1] == get_ident()
    finally:
        release.set()
        window.close()


def test_controls_do_not_execute_without_exact_preview(application, tmp_path):
    calls = []
    window = desktop.Desktop(tmp_path, None, scheduler_loader=lambda *args: calls.append(args))
    window.show()
    window.execute()
    window.approve()
    application.processEvents()
    assert calls == []
    assert window.mode.currentData() == "dry"
    window.close()


def test_workflow_dialog_delivers_progress_and_prevents_close_while_running(application, tmp_path):
    window = desktop.Desktop(tmp_path, None, local_state=tmp_path / "desktop")
    window.open_workflow()
    dialog = window.workflow_dialog
    entered, settled = Event(), []

    def operation(emit, cancel):
        emit("Verifying fixture")
        entered.set()
        assert cancel.wait(5)
        return "settled"

    try:
        dialog.job(operation, settled.append, cancellable=True)
        wait(application, lambda: entered.is_set() and "Verifying fixture" in dialog.events.toPlainText())
        assert not dialog.close()
        assert not window.close()
        assert dialog.cancel_button.isEnabled() and not dialog.tabs.isEnabled()
        dialog.cancel_button.click()
        wait(application, lambda: settled == ["settled"])
        assert dialog.tabs.isEnabled() and dialog.close()
    finally:
        dialog.cancel()
        window.close()


def test_execution_presets_round_trip_without_credentials(application, tmp_path, monkeypatch):
    window = desktop.Desktop(tmp_path, None, local_state=tmp_path / "desktop")
    window.open_workflow()
    dialog = window.workflow_dialog
    fields = dialog.profiles
    try:
        fields.roles["architect"][1].setCurrentText("local-architect")
        fields.roles["implementation"][1].setCurrentText("local-worker")
        policy, workers, architect, attempts, harness, _ = fields.configuration()
        assert (policy.mode, workers, architect, attempts, harness) == (
            "LOCAL", ("local-worker",), "local-architect", (1,), "opencode",
        )
        fields.mode.setCurrentText("HYBRID")
        fields.roles["architect"][0].setCurrentIndex(1)
        policy, workers, _, _, _, _ = fields.configuration()
        assert workers == ("local-worker",)
        assert [model.role for model in policy.paid] == ["architect", "escalation"]
        fields.mode.setCurrentText("CLOUD")
        fields.money.setValue(1)
        fields.key.setText("non-persistent-fixture-credential")
        names = iter(("Flash development", "Flash copy", "Flash renamed"))
        monkeypatch.setattr(dialog, "ask_text", lambda *_: (next(names), True))
        buttons = {button.text(): button for button in dialog.findChildren(widgets.QPushButton)}
        buttons["Save as…"].click()
        buttons["Duplicate…"].click()
        buttons["Rename…"].click()
        assert {fields.saved.itemText(i) for i in range(fields.saved.count())} == {"Flash development", "Flash renamed"}
        fields.mode.setCurrentText("LOCAL")
        buttons["Load"].click()
        policy, workers, _, attempts, harness, _ = fields.configuration()
        assert (policy.mode, workers, attempts, harness) == ("CLOUD", (), (1,), "opencode")
        assert policy.budget.micros == 1_000_000
        assert [model.model for model in policy.paid] == ["deepseek-flash", "deepseek-flash"]
        assert all(model.protocol == "deepseek-flash-non-thinking" for model in policy.paid)
        assert not fields.key.text()
        assert "non-persistent-fixture-credential" not in (tmp_path / "desktop/execution-profiles.ini").read_text()
    finally:
        dialog.close()
        window.close()


def test_gui_model_listing_requires_consent_and_displays_success(application, tmp_path, monkeypatch):
    profile_module = import_module("agentforge.operator_profiles")
    window = desktop.Desktop(tmp_path, None, local_state=tmp_path / "desktop")
    window.open_workflow()
    dialog = window.workflow_dialog
    requested = []
    try:
        dialog.profiles.key.setText("test-list-credential")
        button = next(button for button in dialog.findChildren(widgets.QPushButton)
                      if button.text() == "Check cloud model listing")

        def listing(endpoint, key, expected, cancel):
            requested.append((endpoint, key, expected))
            return ("deepseek-flash",)

        monkeypatch.setattr(profile_module, "check_cloud", listing)
        monkeypatch.setattr(dialog, "ask", lambda *_: False)
        button.click()
        assert not requested
        monkeypatch.setattr(dialog, "ask", lambda *_: True)
        button.click()
        wait(application, lambda: dialog.active is None)
        assert requested == [("https://api.deepseek.com", "test-list-credential", "deepseek-flash")]
        assert "1 advertised models" in dialog.profiles.state.text()
    finally:
        dialog.close()
        window.close()


def test_switching_project_invalidates_preview_and_approval(application, tmp_path):
    window = desktop.Desktop(tmp_path, None, local_state=tmp_path / "state")
    window.preview, window.approved, window.preview_origin = object(), "old", window._paths()
    window._projects_list([{"repo": str(tmp_path / "other"), "config": None}])
    window.inspect = lambda: None
    window.open_project()
    assert window.repository.text() == str(tmp_path / "other")
    assert window.preview is None and window.approved is None
    window.close()


@pytest.mark.parametrize("fails", [False, True])
def test_active_run_owns_navigation_and_delivers_completion(application, tmp_path, monkeypatch, fails):
    entered, release = Event(), Event()
    tokens, routes, controls, settled = [], [], [], []

    def run(identifier, *, digest, cancel, emit):
        assert identifier == "run" and digest == "approval"
        tokens.append(cancel)
        entered.set()
        assert release.wait(5)
        if fails:
            raise ValueError("controlled failure")
        return "settled"

    def load(*origin):
        routes.append(origin)
        return SimpleNamespace(run=run, control=lambda *args: controls.append(args))

    window = desktop.Desktop(tmp_path, None, scheduler_loader=load, local_state=tmp_path / "state")
    wait(application, lambda: not window.jobs)
    window.configuration.setText(str(tmp_path / "cfg.json"))
    window.refresh = lambda: None
    window._show_preview = settled.append
    origin = window._paths()
    window._projects_list([{"repo": str(tmp_path / "other"), "config": None}])
    window.preview = SimpleNamespace(id="run", request=None)
    window.approved, window.preview_origin = "approval", origin
    dialogs = []
    monkeypatch.setattr(widgets.QFileDialog, "getExistingDirectory", lambda *a: dialogs.append(a))
    monkeypatch.setattr(window, "_fields", lambda *a: dialogs.append(a))
    try:
        window.execute()
        wait(application, entered.is_set)
        window.open_project()
        window.create_disposable()
        window.configure_project()
        window.repository.setText(str(tmp_path / "other"))
        window.configuration.setText(str(tmp_path / "different.json"))
        assert window._paths() == origin and dialogs == []
        assert not window.repository.isEnabled() and not window.configuration.isEnabled()
        window.cancel()
        assert tokens[0].is_set()
        wait(application, lambda: bool(controls))
        release.set()
        wait(application, lambda: window.started is None and not window.jobs)
        assert controls == [("cancel", "run")]
        assert routes == [origin, origin]
        assert settled == ([] if fails else ["settled"])
        assert window.repository.isEnabled() and window.configuration.isEnabled()
        if fails:
            assert "controlled failure" in window.events.toPlainText()
    finally:
        release.set()
        window.close()


def test_configuration_confirmation_does_not_follow_navigation(application, tmp_path, monkeypatch):
    window = desktop.Desktop(tmp_path, None, local_state=tmp_path / "state")
    wait(application, lambda: not window.jobs)
    window.configuration.setText(str(tmp_path / "original.json"))
    origin = window._paths()
    calls = []

    def confirm(*_):
        calls.append("confirm")
        window.configuration.setText(str(tmp_path / "other.json"))
        return True

    monkeypatch.setattr(window, "_confirm", confirm)
    monkeypatch.setattr(window, "_decision", lambda *_: calls.append("decision"))
    task = SimpleNamespace(scope=["note.txt"], gates=[])
    window._approve_configuration(origin, {"task": "T"}, origin[1], (2, "sha"), task)
    window._approve_configuration(origin, {"task": "T"}, origin[1], (2, "sha"), task)
    assert calls == ["confirm"] and not window.jobs
    window.close()


def test_diagnostics_and_gates_are_separate_and_cancel_sets_only_token(application, tmp_path):
    window = desktop.Desktop(tmp_path, None, local_state=tmp_path / "state")
    window._show_gates([{"gate": "pytest", "outcome": "FAIL"}])
    window._show_provider({"category": "infrastructure", "provider_exit": 1})
    assert "pytest" in window.gate_details.toPlainText()
    assert "pytest" not in window.provider_details.toPlainText()
    assert window.execution_panels.currentIndex() == 2
    window.cancel_event = Event()
    window.cancel()
    assert window.cancel_event.is_set()
    window.close()


def test_provider_diagnostic_round_trip_through_desktop(application, tmp_path, monkeypatch):
    diagnostics = import_module("agentforge.diagnostics")
    transport = import_module("agentforge.local_transport")
    backend = desktop.DockerBackend(tmp_path / "docker.exe", tmp_path)
    attempt = {"type": "error", "error": {"data": {
        "statusCode": 503, "message": "Authorization: Basic private-value", "body": "request-body-value",
    }}}
    raw = b"AF03_EVENT " + base64.b64encode(json.dumps(attempt).encode()) + b"\n"
    backend._write_diagnostics(tmp_path, transport.AttachedResult("EXITED", 1, stderr=raw), "removed")
    record = tmp_path / "execution.json"
    public = diagnostics.public_diagnostics(diagnostics.read_record(record))
    window = desktop.Desktop(tmp_path, None, local_state=tmp_path / "state",
                             scheduler_loader=lambda *_: SimpleNamespace(diagnostics=lambda _: public))
    window.inspection_run = "saved-attempt"
    window.show_diagnostics()
    wait(application, lambda: window.provider_report is not None)
    target = tmp_path / "diagnostic.json"
    monkeypatch.setattr(widgets.QFileDialog, "getSaveFileName", lambda *_, **kw: (str(target), "JSON"))
    window.export_provider()
    wait(application, lambda: not window.jobs)
    displayed = window.provider_details.toPlainText()
    assert json.loads(target.read_bytes()) == json.loads(displayed) == public
    assert public["provider_errors"] == [
        {"type": "error", "message": "[withheld]", "http_status": 503, "capture": "captured"},
    ]
    for data in (record.read_bytes(), displayed.encode(), target.read_bytes()):
        assert all(value not in data for value in (b"private-value", b"request-body-value", b"AF03_EVENT"))
    window.close()


def test_structured_profile_edit_invalidates_preview(application, tmp_path, monkeypatch):
    profile_module = import_module("agentforge.agent_profiles")
    schedule_module = import_module("agentforge.scheduler")
    cfg = tmp_path / "external.json"
    repo = tmp_path / "source"
    repo.mkdir()
    initial = desktop.SchedulerFiles(
        workspace=str(tmp_path / "control"),
        schedule=schedule_module.Schedule(
            profiles=profile_module.Profiles(
                profiles={"local": profile_module.ProfileEntry(provider="opencode", model="ollama/model")},
                chains={"chain": profile_module.Chain(profiles=("local",))},
            ), chain="chain", gates={},
        ),
    )
    cfg.write_text(initial.model_dump_json(), encoding="utf-8")
    window = desktop.Desktop(repo, None, local_state=tmp_path / "state",
                             scheduler_loader=lambda *_: SimpleNamespace(dry_run=lambda: {"current": None}))
    window.configuration.setText(str(cfg))
    window._load_editor(cfg, initial)
    window.preview, window.approved, window.preview_origin = object(), "old", window._paths()
    monkeypatch.setattr(widgets.QInputDialog, "getItem", lambda *args, **kwargs: ("local", True))
    monkeypatch.setattr(window, "_confirm", lambda *_: True)
    monkeypatch.setattr(window, "_fields", lambda *_: {
        "model": "ollama/model", "max_attempts": "2", "timeout_seconds": "200",
        "context_bytes": "4096", "output_bytes": "2048", "chain": "local",
    })
    window.edit_profile()
    assert window.preview is None and window.approved is None
    wait(application, lambda: not window.jobs)
    updated = desktop.SchedulerFiles.model_validate_json(cfg.read_bytes())
    assert updated.schedule.profiles.profiles["local"].max_attempts == 2
    assert updated.schedule.profiles.profiles["local"].approvals == ()
    window.close()


def test_task_form_builds_typed_declarations(application, tmp_path, monkeypatch):
    window = desktop.Desktop(tmp_path, None, local_state=tmp_path / "state")
    authored = []
    monkeypatch.setattr(window, "_fields", lambda *_: {
        "id": "T", "milestone": "M", "title": "Update note", "objective": "New contents",
        "spec": "AGENTS.md", "depends_on": "A, B", "scope": "note.txt",
        "acceptance": "Approved bytes", "style": "File digest",
    })
    monkeypatch.setattr(window, "_draft", lambda create: authored.append(create()))
    window.draft_task()
    assert authored[0].depends_on == ["A", "B"]
    assert authored[0].scope == ["note.txt"]
    assert authored[0].gates[0].type == "file"
    window.close()
