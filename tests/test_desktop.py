import time
from importlib import import_module
from threading import Event, get_ident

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
