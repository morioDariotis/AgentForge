import json
import os
from hashlib import sha256
from importlib import import_module
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
workspace_tests = import_module("test_human_workspace")
desktop = workspace_tests.desktop
widgets = workspace_tests.widgets
application = workspace_tests.application
environment = workspace_tests.environment
controlled_backend = workspace_tests.controlled_backend
core = import_module("PySide6.QtCore")
gui = import_module("PySide6.QtGui")

OBJECTIVE = "добавь в конец файла сумму 2+2"
TITLE = "Добавление результата вычисления"
CRITERION = "В конце файла добавлена строка 4"


def screenshot(app, window, name):
    dest = os.environ.get("AF042_R01_SCREENSHOTS")
    if dest:
        app.processEvents()
        assert window.grab().save(str(Path(dest) / f"AF04.2-R01-{name}.png"))


@pytest.fixture(autouse=True)
def capture_font(application):
    if os.environ.get("AF042_R01_SCREENSHOTS"):
        # Install the offscreen font before child widgets inherit their defaults.
        screenshot_font(application)


def screenshot_font(app):
    if os.name == "nt" and not app.property("captureFont"):
        font = gui.QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts" / "segoeui.ttf"))
        assert font >= 0
        app.setFont(gui.QFont(gui.QFontDatabase.applicationFontFamilies(font)[0], 10))
        app.setProperty("captureFont", True)


def test_dark_dialog_and_combo_popup(application, tmp_path, environment):
    theme = import_module("agentforge.desktop_theme")
    window = desktop.Desktop(tmp_path, None, local_state=tmp_path / "state")
    window.resize(1280, 800)
    window.show()
    screenshot(application, window, "home")
    window.navigation.setCurrentRow(4)
    other = environment.coding[0].model_copy(update={"id": "sha256:" + "3" * 64, "description": "Second fixture image"})
    window._show_environment(environment.model_copy(update={"coding": (*environment.coding, other)}))
    window.coding_image.showPopup()
    try:
        assert window.coding_image.view().isVisible()
        palette = window.coding_image.view().palette()
        role = gui.QPalette.ColorRole
        assert palette.color(role.Text) == gui.QColor(theme.TEXT)
        assert palette.color(role.HighlightedText) == gui.QColor(theme.TEXT)
        assert palette.color(role.Base) == gui.QColor(theme.INPUT)
        assert palette.color(role.Highlight) == gui.QColor(theme.SELECTED)
        assert window.coding_image.view().model().rowCount() == 2
        popup = window.coding_image.view().window()
        assert popup is not window and popup.isVisible()
        if target := os.environ.get("AF042_R01_SCREENSHOTS"):
            # A popup is a distinct Qt window. Grab the two surfaces and composite at their real positions.
            screenshot(application, window, "settings")
            canvas = window.grab()
            point = window.mapFromGlobal(popup.mapToGlobal(core.QPoint()))
            painter = gui.QPainter(canvas)
            painter.drawPixmap(point, popup.grab())
            painter.end()
            assert canvas.save(str(Path(target) / "AF04.2-R01-settings.png"))
        with_dialog = widgets.QMessageBox(window)
        assert with_dialog.palette().color(role.Window) == gui.QColor(theme.BACKGROUND)
    finally:
        window.coding_image.hidePopup()
        window.close()


def test_manual_russian_task_validation_edit_and_prompt(application, tmp_path, monkeypatch, environment, controlled_backend):
    project_workspace = import_module("agentforge.project_workspace")
    root = project_workspace.disposable(tmp_path)
    project = desktop.ProjectRuntime(root)
    milestone = project_workspace.draft(project, desktop.Milestone(id="LAB", title="Laboratory"))
    review = desktop.Review(reviewer="Fixture operator", reference="reviewed-milestone")
    project.apply(milestone, confirmed=True, digest=project.preview(milestone)["digest"], decision=review)
    local = tmp_path / "state"
    local.mkdir()
    window = desktop.Desktop(root, None, local_state=local)
    window.resize(1280, 800)
    window.show()
    window.operator.setText("Fixture operator")
    window._show_environment(environment)
    monkeypatch.setattr(window, "_confirm", lambda *_: True)
    window.save_environment()
    workspace_tests.wait(application, lambda: window.settings is not None)
    assert window.milestones.count() == 0

    def drive(action, interact):
        failures = []

        def modal():
            dialog = application.activeModalWidget()
            try:
                assert isinstance(dialog, widgets.QDialog)
                ok = dialog.findChild(widgets.QDialogButtonBox).button(widgets.QDialogButtonBox.StandardButton.Ok)
                interact(dialog, ok)
            except (AssertionError, AttributeError) as exc:
                failures.append(exc)
                if dialog:
                    dialog.reject()

        core.QTimer.singleShot(0, modal)
        action()
        if failures:
            raise failures[0]
        workspace_tests.wait(application, lambda: not window.jobs)

    def create(dialog, ok):
        field = lambda key: dialog.findChild(widgets.QLineEdit, key)
        pick = dialog.findChild(widgets.QComboBox, "milestone")
        assert pick.findText("LAB") != -1
        pick.setCurrentText("LAB")
        field("title").setText(TITLE)
        field("objective").setText(OBJECTIVE)
        field("id").setText("LAB.02")
        field("acceptance").setText(CRITERION)
        screenshot(application, dialog, "task")
        field("id").clear()
        field("acceptance").clear()
        field("scope").clear()
        field("depends_on").setText("UNKNOWN")
        ok.click()
        errors = dialog.findChild(widgets.QLabel, "fieldErrors")
        assert "Task ID is required." in errors.text()
        assert "Specify at least one exact writable file." in errors.text()
        assert "Enter an acceptance criterion." in errors.text()
        assert "prerequisite does not exist" in errors.text()
        assert field("objective").text() == OBJECTIVE and field("title").text() == TITLE
        assert field("id").property("invalid") is True
        screenshot(application, dialog, "validation")
        field("scope").setText("note.txt")
        field("depends_on").clear()
        field("acceptance").setText(CRITERION)
        field("id").setText("LAB 02")
        ok.click()
        assert "Use a task ID without spaces." in errors.text()
        field("id").setText("LAB.02")
        ok.click()

    drive(window.draft_task, create)
    task = project.view().task("LAB.02")
    assert task.objective == OBJECTIVE and task.title == TITLE and task.acceptance == [CRITERION]
    assert task.depends_on == [] and task.scope == ["note.txt"]
    assert window.tasks.item(0, 0).text() == "LAB.02" and "revision 3 approved" in window.plan_notice.text()
    portable = import_module("agentforge.portable")
    assert portable.PortablePlan.from_json(project.view().plan.to_json()) == project.view().plan

    def duplicate(dialog, ok):
        fields = {"id": "LAB.02", "title": TITLE, "objective": OBJECTIVE, "acceptance": CRITERION}
        dialog.findChild(widgets.QComboBox, "milestone").setCurrentText("LAB")
        for key, value in fields.items():
            dialog.findChild(widgets.QLineEdit, key).setText(value)
        ok.click()
        assert "already exists" in dialog.findChild(widgets.QLabel, "fieldErrors").text()
        dialog.reject()

    drive(window.draft_task, duplicate)
    assert project.view().plan.revision == 3
    window.tasks.selectRow(0)

    def edit(dialog, ok):
        identity = dialog.findChild(widgets.QLineEdit, "id")
        assert identity.isReadOnly() and identity.text() == "LAB.02"
        dialog.findChild(widgets.QLineEdit, "objective").setText(OBJECTIVE + " (2 + 2 = 4; 4 ≥ 2)")
        dialog.findChild(widgets.QLineEdit, "scope").setText("note.txt, result.txt")
        ok.click()

    drive(window.edit_task, edit)
    view = project.view()
    assert view.plan.revision == 4 and len([item for item in view.plan.tasks if item.id == "LAB.02"]) == 1
    assert view.task("LAB.02").scope == ["note.txt", "result.txt"]
    config = Path(window.settings.settings.controls) / "scheduler.json"
    project_workspace.configure(project, "LAB.02", {
        "docker": environment.docker.path, "coding": environment.coding[0].id, "models": environment.models[0],
        "file": "note.txt", "hash": sha256(b"after\n").hexdigest(),
    }, review, config)
    service = desktop.load_scheduler(root, config)
    service.authorize_task("LAB.02", review)
    request = service.prepare("step", task="LAB.02")
    prompt = json.loads(request.prompt)
    assert prompt["objective"] == OBJECTIVE + " (2 + 2 = 4; 4 ≥ 2)" and prompt["acceptance"] == [CRITERION]
    assert request.approval is not None
    window.close()


def test_laboratory_dark_completed_response(application, tmp_path):
    window = desktop.Desktop(tmp_path, None, local_state=tmp_path / "state")
    window.resize(1280, 800)
    window.show()
    window.navigation.setCurrentRow(2)
    assert not window.lab_launch.isEnabled() and not window.lab_cancel_button.isEnabled()
    window.lab_models.addItem("qwen3.5:9b")
    window.lab_prompt.setPlainText("Сколько будет 2 + 2?")
    window.lab_tokens.setValue(2048)
    window.lab_timeout.setValue(60)
    assert window.lab_launch.isEnabled()
    window._lab_complete(({"id": "controlled-preview", "kind": "playground", "model": "qwen3.5:9b",
                           "outcome": "completed", "finish_reason": "stop", "duration": 1.25,
                           "usage": {"input": 29, "output": 10}}, "Два плюс два равно четырём."))
    assert "Finish reason: stop" in window.lab_result.toPlainText()
    assert "равно четырём" in window.lab_result.toPlainText()
    screenshot(application, window, "laboratory")
    window.close()
