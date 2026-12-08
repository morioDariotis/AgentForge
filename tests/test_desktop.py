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


def test_switching_project_invalidates_preview_and_approval(application, tmp_path):
    window = desktop.Desktop(tmp_path, None, local_state=tmp_path / "state")
    window.preview, window.approved, window.preview_origin = object(), "old", window._paths()
    window._projects_list([{"repo": str(tmp_path / "other"), "config": None}])
    window.inspect = lambda: None
    window.open_project()
    assert window.repository.text() == str(tmp_path / "other")
    assert window.preview is None and window.approved is None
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
