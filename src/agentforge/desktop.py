"""A responsive desktop frontend for the same trusted scheduler as the CLI."""

import json
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import monotonic

from .agent_profiles import Profiles
from .application import ProjectRuntime
from .docker_backend import DockerBackend
from .gate_engine import redact
from .gate_spec import GateError, fingerprint
from .guided_experiment import TASK, ExperimentDecisions, setup_experiment
from .laboratory import TIMEOUT, TOKENS, Laboratory, desktop_state, model_connection
from .local_model_identity import observe_identity
from .portable import Milestone
from .project_workspace import (
    ProjectLibrary,
    configure,
    disposable,
    draft,
    gate_declarations,
)
from .readiness import next_task, progress, readiness
from .repository import _directory, _entry, initialize_repository, inspect_repository
from .result_integration import integrate_result, preview_integration
from .runtime import Review
from .scheduler_cli import SchedulerFiles, json_value, load_scheduler
from .task_form import TaskFormError, task_from_form
from .workspace_settings import DesktopSettings, SettingsStore, discover_environment

# Load the core models before Qt installs its import hooks.
# isort: split
from PySide6.QtCore import (
    QObject,
    QRunnable,
    QSettings,
    QSignalBlocker,
    Qt,
    QThreadPool,
    QTimer,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)


class JobSignals(QObject):
    done = Signal(object, object)
    failed = Signal(object, str)
    event = Signal(object)


class Job(QRunnable):
    def __init__(self, operation, done, failed):
        super().__init__()
        self.operation = operation
        self.done = done
        self.failed = failed
        self.signals = JobSignals()

    def run(self):
        try:
            self.signals.done.emit(self, self.operation(self.signals.event.emit))
        except Exception as exc:  # noqa: BLE001 - display trusted service failures without aborting Qt
            self.signals.failed.emit(self, redact(str(exc))[:1024])


class Desktop(QMainWindow):
    def __init__(self, repository: Path, configuration: Path | None, scheduler_loader=load_scheduler, *,
                 local_state=None, environment_discovery=discover_environment):
        super().__init__()
        from .desktop_theme import apply_theme

        apply_theme(QApplication.instance())
        self.setWindowTitle("AgentForge")
        self.resize(1260, 820)
        self.loader = scheduler_loader
        self.pool = QThreadPool(self)
        self.jobs = []
        self.preview = None
        self.approved = None
        self.cancel_event = None
        self.started = None
        self.execution_fields = None
        self.execution_run = None
        self.snapshot = None
        self.task_milestones = {}
        self.editor_source = None
        self.editor_files = None
        self.inspection_run = None
        self.local_state = local_state if local_state is not None else desktop_state()
        self.laboratory = Laboratory(self.local_state / "laboratory")
        self.library = ProjectLibrary(self.local_state / "projects")
        self.settings_store = SettingsStore(self.local_state)
        self.settings = None
        self.environment_discovery = environment_discovery
        self.environment = None
        self.lab_cancel = None
        self.lab_report = None
        self.provider_report = None
        self.guided_origin = None
        self.guided_settings = None
        self.experiment_dialog = None
        self.workflow_dialog = None
        self.form_drafts = {}
        self.editing_task = None
        self.preferred_milestone = None

        pages = QTabWidget()
        self.pages = pages
        pages.tabBar().hide()
        frame = QWidget()
        frame.setObjectName("workspace")
        shell = QHBoxLayout(frame)
        shell.setContentsMargins(0, 0, 0, 0)
        rail = QWidget()
        rail.setObjectName("sidebar")
        rail.setFixedWidth(180)
        navigation = QVBoxLayout(rail)
        navigation.setContentsMargins(12, 16, 12, 12)
        brand = QLabel("AgentForge")
        brand.setObjectName("brand")
        navigation.addWidget(brand)
        self.navigation = QListWidget()
        navigation.addWidget(self.navigation)
        shell.addWidget(rail)
        body = QVBoxLayout()
        body.setContentsMargins(18, 12, 14, 12)
        self.workspace_routes = QHBoxLayout()
        body.addLayout(self.workspace_routes)
        body.addWidget(pages)
        shell.addLayout(body, 1)
        self.setCentralWidget(frame)
        self.setMinimumSize(720, 540)
        home = self._tab(pages, "Home", scroll=True)
        self._title(home, "Workspace", "Create a scoped experiment or reopen a project to review its work.")
        self.home_primary = QPushButton("Set up local environment")
        self.home_primary.setProperty("primary", True)
        self.home_primary.clicked.connect(self._home_action)
        home.addWidget(self.home_primary)
        workflow_button = QPushButton("Autonomous development")
        workflow_button.clicked.connect(self.open_workflow)
        home.addWidget(workflow_button)
        self.home_recent = QLabel("No saved projects yet.")
        self.home_recent.setWordWrap(True)
        home.addWidget(self.home_recent)
        self.home_latest = QLabel("No experiment recorded in this session.")
        self.home_latest.setWordWrap(True)
        home.addWidget(self.home_latest)
        home.addStretch()
        overview = self._tab(pages, "Overview")
        self._title(overview, "Overview", "Check which tasks are ready and what is blocking execution.")
        self.overview = self._text(overview)
        self.overview.setPlainText("Open or create a project to see its plan, readiness and execution blockers.")
        overview.addLayout(self._buttons(("Refresh project status", self.refresh),))
        project_layout = self._tab(pages, "Project runtime", scroll=True)
        self._title(project_layout, "Projects", "Open a saved project or select an existing repository.")
        self.saved_projects = QComboBox()
        project_layout.addWidget(self.saved_projects)
        project_layout.addLayout(self._buttons(
            ("Save project", self.remember_project), ("Open saved project", self.open_project),
            ("Open repository", self.open_repository),
            ("Create disposable lab", self.create_disposable),
        ))
        self.repository = QLineEdit(str(repository))
        self.configuration = QLineEdit(str(configuration) if configuration else "")
        form = QFormLayout()
        form.addRow("Repository", self._path_row(self.repository, True))
        form.addRow("Local scheduler configuration", self._path_row(self.configuration, False))
        project_layout.addLayout(form)
        project_layout.addLayout(self._buttons(
            ("Inspect", self.inspect), ("Connect repository", self.onboard), ("Initialize runtime", self.initialize),
            ("Create scheduler configuration", self.configure_project),
        ))
        self.project_status = self._text(project_layout)

        task_layout = self._tab(pages, "Plan")
        self._title(task_layout, "Plan", "Review goals, dependencies, and approved write scope.")
        self.milestones = QComboBox()
        self.milestones.currentIndexChanged.connect(self.render_tasks)
        task_layout.addWidget(self.milestones)
        self.progress = QLabel()
        task_layout.addWidget(self.progress)
        self.tasks = QTableWidget(0, 6)
        self.tasks.setHorizontalHeaderLabels(["Task", "Title", "Dependencies", "State", "Gates", "Blockers"])
        self.tasks.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.tasks.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tasks.itemSelectionChanged.connect(self._task_details)
        self.repository.textChanged.connect(self._project_changed)
        self.configuration.textChanged.connect(self._project_changed)
        task_layout.addWidget(self.tasks)
        self.task_details = QLabel()
        self.task_details.setWordWrap(True)
        task_layout.addWidget(self.task_details)
        self.plan_notice = QLabel()
        self.plan_notice.setWordWrap(True)
        task_layout.addWidget(self.plan_notice)
        task_layout.addLayout(self._buttons(("Refresh", self.refresh), ("Approve selected task", self.ready),
                                            ("Draft milestone", self.draft_milestone), ("Draft task", self.draft_task),
                                            ("Edit selected task", self.edit_task)))

        profile_layout = self._tab(pages, "Agents", scroll=True)
        profile_layout.addLayout(self._buttons(
            ("Load configuration", self.load_profiles), ("Save configuration", self.save_profiles),
            ("Edit chain and profile", self.edit_profile), ("Advanced JSON", self.toggle_profiles),
            ("Discover approved local models", self.discover), ("Preflight selected task", self.preflight),
        ))
        self.profile_editor = self._text(profile_layout, editable=True)
        self.profile_editor.hide()
        self.profile_status = self._text(profile_layout)
        self.profile_status.setMaximumHeight(145)

        execution_layout = self._tab(pages, "Execution", scroll=True)
        self._title(execution_layout, "Execution", "Preview the exact attempt before allowing the local worker to run.")
        form = QFormLayout()
        self.mode = QComboBox()
        self.mode.addItem("Dry Run", "dry")
        self.mode.addItem("Step", "step")
        self.mode.addItem("Supervised", "supervised")
        form.addRow("Mode", self.mode)
        self.checkpoint = QLineEdit()
        form.addRow("Approved repair or composition SHA", self.checkpoint)
        execution_layout.addLayout(form)
        self.activity = QLabel()
        execution_layout.addWidget(self.activity)
        self.guided_launch = QPushButton("Approve and start this attempt")
        self.guided_launch.setProperty("primary", True)
        self.guided_launch.setToolTip("The exact scoped preview is shown before launch.")
        self.guided_launch.clicked.connect(self.approve_and_start)
        self.guided_launch.hide()
        execution_layout.addWidget(self.guided_launch)
        self.guided_retry = QPushButton("Review repair preview")
        self.guided_retry.setProperty("primary", True)
        self.guided_retry.clicked.connect(self.prepare_guided_repair)
        self.guided_retry.hide()
        execution_layout.addWidget(self.guided_retry)
        execution_layout.addLayout(self._buttons(("Preview", self.prepare), ("Cancel", self.cancel)))
        self._advanced(execution_layout, self._buttons(
            ("Approve preview", self.approve), ("Start", self.execute), ("Pause", self.pause),
            ("Resume", self.resume), ("Recover", self.recover), ("Resume verification", self.reverify),
        ), "Execution controls")
        self.execution_page = pages.widget(pages.count() - 1)
        self.execution_panels = QTabWidget()
        execution_layout.addWidget(self.execution_panels)
        self.execution_details = self._text(self._tab(self.execution_panels, "Preview and result"))
        self.gate_details = self._text(self._tab(self.execution_panels, "Verified gates"))
        provider_panel = self._tab(self.execution_panels, "Provider diagnostics")
        self.provider_details = self._text(provider_panel)
        provider_panel.addLayout(self._buttons(("Copy diagnostic report", self.copy_provider),
                                               ("Export diagnostic report", self.export_provider)))
        self.execution_decision = QLabel("Preview an approved task to enable Start.")
        execution_layout.addWidget(self.execution_decision)
        self.preview_origin = None
        self.events = self._text(execution_layout)
        self.events.document().setMaximumBlockCount(200)
        self._advanced(execution_layout, self._buttons(
            ("Read evidence", self.show_evidence), ("Attempt history", self.show_history),
            ("Provider diagnostics", self.show_diagnostics),
            ("Candidate diff", self.show_diff), ("Copy attempt ID", self.copy_attempt),
            ("Advanced preview", self.advanced_preview),
            ("Record independent acceptance", self.accept),
        ), "Evidence tools")
        results = self._tab(pages, "Results", scroll=True)
        self.results = results
        self._title(results, "Results", "Verification, independent acceptance, and branch integration are separate steps.")
        results.addLayout(self._buttons(("Inspect candidate diff", self.show_diff),
                                        ("Read verified gates", self.show_evidence),
                                        ("Review and accept candidate", self.accept),
                                        ("Attempt history", self.show_history)))
        results.addLayout(self._buttons(("Open candidate folder", self.open_candidate),
                                        ("Preview local result branch", self.preview_result_branch)))
        self.result_summary = QLabel("No candidate selected. Run a task or select a saved attempt.")
        self.result_summary.setWordWrap(True)
        results.addWidget(self.result_summary)
        self.result_diff = self._text(results)
        self.result_diff.setPlaceholderText("The candidate diff appears here for independent review.")
        lab_layout = self._tab(pages, "Laboratory", scroll=True)
        self._title(lab_layout, "Laboratory", "Try a local model or run a separate agent experiment.")
        lab_layout.addWidget(QLabel("Local text playground · No repository or tools"))
        self.lab_models = QComboBox()
        lab_layout.addWidget(self.lab_models)
        lab_layout.addWidget(QLabel("Prompt"))
        self.lab_prompt = self._text(lab_layout, editable=True)
        self.lab_prompt.setPlaceholderText("Standalone text for the local model")
        self.lab_prompt.setMaximumHeight(120)
        limits = QFormLayout()
        self.lab_tokens = QSpinBox()
        self.lab_tokens.setRange(1, 4096)
        self.lab_tokens.setValue(TOKENS)
        self.lab_timeout = QSpinBox()
        self.lab_timeout.setRange(1, 300)
        self.lab_timeout.setValue(TIMEOUT)
        limits.addRow("Generation token budget", self.lab_tokens)
        limits.addRow("Timeout (seconds)", self.lab_timeout)
        lab_layout.addLayout(limits)
        self.lab_launch = QPushButton("Preview local chat")
        self.lab_launch.setProperty("primary", True)
        self.lab_launch.clicked.connect(self.lab_preview)
        lab_layout.addWidget(self.lab_launch)
        self.lab_cancel_button = QPushButton("Cancel chat")
        self.lab_cancel_button.clicked.connect(self.lab_stop)
        lab_layout.addWidget(self.lab_cancel_button)
        self.lab_hint = QLabel()
        lab_layout.addWidget(self.lab_hint)
        lab_layout.addLayout(self._buttons(("Check local inventory", self.lab_discover),
                                           ("Experiment history", self.lab_history)))
        lab_layout.addWidget(QLabel("Response"))
        self.lab_result = self._text(lab_layout)
        lab_layout.addWidget(QLabel("Agent experiments use separate, scoped task execution"))
        lab_layout.addLayout(self._buttons(
            ("Run controlled agent fixture", self.lab_smoke),
            ("New isolated agent experiment", self._home_action),
            ("Copy report", self.lab_copy), ("Export report", self.lab_export),
        ))
        self.lab_models.currentTextChanged.connect(self._lab_controls)
        self.lab_prompt.textChanged.connect(self._lab_controls)
        self._lab_controls()
        analytics = self._tab(pages, "Analytics")
        analytics.addLayout(self._buttons(("Compare latest task attempts", self.show_comparison),))
        self.comparison = self._text(analytics)
        settings_layout = self._tab(pages, "Settings", scroll=True)
        self._title(settings_layout, "Environment setup", "Review installed tools, local models and pinned images.")
        self._settings_page(settings_layout)
        settings_layout.addLayout(self._buttons(("Configure providers and execution profiles", self.open_profiles),))
        hub = self._tab(pages, "Projects")
        self._title(hub, "Projects", "Choose a repository to start or continue a development objective.")
        self.workbench_projects = QListWidget()
        self.workbench_projects.setObjectName("project-list")
        hub.addWidget(self.workbench_projects)
        self.project_empty = QLabel("No registered projects. Browse to a clean Git repository to start.")
        hub.addWidget(self.project_empty)
        self.workbench_projects.itemDoubleClicked.connect(lambda _: self.open_workbench_project())
        hub.addLayout(self._buttons(("Open selected project", self.open_workbench_project),
                                    ("Browse repository…", self.browse_workbench_project)))
        for title, icon in (("Projects", QStyle.StandardPixmap.SP_DirIcon),
                            ("Development", QStyle.StandardPixmap.SP_FileDialogDetailedView),
                            ("Sessions", QStyle.StandardPixmap.SP_FileIcon),
                            ("Settings", QStyle.StandardPixmap.SP_ComputerIcon),
                            ("Advanced", QStyle.StandardPixmap.SP_FileDialogListView)):
            self.navigation.addItem(QListWidgetItem(self.style().standardIcon(icon), title))
        self.navigation.currentTextChanged.connect(self._navigate)
        self.workspace_buttons = []
        for name in ("Home", "Project runtime", "Overview", "Plan", "Execution", "Results", "Agents", "Laboratory", "Analytics"):
            button = QPushButton(name)
            button.clicked.connect(lambda _, page=name: self._navigate(page))
            self.workspace_routes.addWidget(button)
            self.workspace_buttons.append(button)
        self.navigation.setCurrentRow(0)
        self._home_state()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_elapsed)
        self.timer.start(250)
        self.statusBar().showMessage("Select a registered repository or browse to another clean Git checkout.")
        if self.library.directory.exists():
            self._job(lambda _: self.library.entries(), self._projects_list)
        if configuration:
            self.refresh()

    def _navigate(self, name):
        if self.workflow_dialog and self.workflow_dialog.active and name not in ("Development", "Sessions"):
            with QSignalBlocker(self.navigation):
                self.navigation.setCurrentRow(1)
            self.statusBar().showMessage("Wait for the active operation or cancel it in Development.")
            return
        if name in ("Development", "Sessions"):
            self.open_workflow()
            if name == "Sessions" and self.workflow_dialog is not None and not self.workflow_dialog.active:
                self.workflow_dialog.tabs.setCurrentIndex(3)
            return
        if name == "Advanced":
            name = "Home"
        project = name in ("Home", "Project runtime", "Overview", "Plan", "Execution", "Results", "Agents",
                           "Laboratory", "Analytics")
        for button in self.workspace_buttons:
            button.setVisible(project)
        if project:
            with QSignalBlocker(self.navigation):
                self.navigation.setCurrentRow(4)
        for index in range(self.pages.count()):
            if self.pages.tabText(index) == name:
                self.pages.setCurrentIndex(index)
                break

    def _home_state(self):
        self.home_primary.setText("New experiment" if self.settings else "Set up local environment")

    def _home_action(self):
        if self.settings:
            self.new_experiment()
        else:
            self.navigation.setCurrentRow(3)

    def open_workflow(self):
        from .workflow_dialog import WorkflowDialog

        if self.started is not None or self.lab_cancel is not None:
            self.statusBar().showMessage("Settle the active legacy operation before opening Development.")
            return
        if self.workflow_dialog is None:
            self.workflow_dialog = WorkflowDialog(self, Job)
            self.workflow_dialog.setWindowFlags(Qt.WindowType.Widget)
            self.pages.addTab(self.workflow_dialog, "Development")
        for button in self.workspace_buttons:
            button.hide()
        self.pages.setCurrentWidget(self.workflow_dialog)
        self.statusBar().showMessage("Review the current workflow stage before authorizing an operation.")
        if self.navigation.currentRow() not in (1, 2):
            with QSignalBlocker(self.navigation):
                self.navigation.setCurrentRow(1)
        self.workflow_dialog.show()

    def open_profiles(self):
        self.open_workflow()
        if self.workflow_dialog is not None and not self.workflow_dialog.active:
            self.workflow_dialog.tabs.setCurrentIndex(4)

    def open_workbench_project(self):
        item = self.workbench_projects.currentItem()
        if item is not None:
            self.open_workflow()
            if self.workflow_dialog is None or self.workflow_dialog.active:
                return
            source = item.data(Qt.ItemDataRole.UserRole)
            self.workflow_dialog.source.setText(source)
            self.workflow_dialog.tabs.setCurrentIndex(0)
            self.save_selection("project", source)

    def browse_workbench_project(self):
        path = QFileDialog.getExistingDirectory(self, "Select a project repository")
        if path:
            self.open_workflow()
            if self.workflow_dialog is None or self.workflow_dialog.active:
                return
            self.workflow_dialog.source.setText(path)
            self.workflow_dialog.register_project()
            self.workflow_dialog.tabs.setCurrentIndex(0)

    def selection_store(self):
        path = self.local_state / "workbench-selection.ini"
        if self.local_state.exists():
            _directory(self.local_state)
            info = _entry(path, directory=False, missing=True)
            if info and (info.st_nlink != 1 or info.st_size > 8192):
                raise GateError("Workbench selection storage is unsafe.")
        return QSettings(str(path), QSettings.Format.IniFormat)

    def saved_selection(self, key):
        try:
            return self.selection_store().value(key, "", type=str)
        except (ValueError, OSError):
            return ""

    def save_selection(self, key, value):
        try:
            preferences = self.selection_store()
            preferences.setValue(key, value)
            preferences.sync()
        except (ValueError, OSError):
            self.statusBar().showMessage("Local workbench selection could not be saved.")

    def _settings_page(self, layout):
        layout.addWidget(QLabel("Review the local environment once, then reuse it for each experiment."))
        form = QFormLayout()
        self.operator = QLineEdit()
        self.projects_directory = QLineEdit(str(self.local_state.parent / "Experiments"))
        self.control_directory = QLineEdit(str(self.local_state / "controls"))
        self.coding_image = QComboBox()
        self.verifier_image = QComboBox()
        self.default_chain = QLineEdit()
        form.addRow("Display identity", self.operator)
        form.addRow("Experiment directory", self.projects_directory)
        form.addRow("Separate control-state directory", self.control_directory)
        form.addRow("Coding image", self.coding_image)
        form.addRow("Verifier image (optional)", self.verifier_image)
        form.addRow("Models in priority order, separated by commas", self.default_chain)
        layout.addLayout(form)
        layout.addLayout(self._buttons(("Check installed tools and local inventory", self.check_environment),
                                        ("Review and save settings", self.save_environment)))
        self.environment_status = self._text(layout)
        try:
            self.settings = self.settings_store.load()
        except (ValueError, OSError) as exc:
            self.environment_status.setPlainText(redact(str(exc))[:1024])
        if self.settings:
            item = self.settings.settings
            self.operator.setText(item.operator)
            self.projects_directory.setText(item.projects)
            self.control_directory.setText(item.controls)
            self.default_chain.setText(", ".join(item.chain))
            self.lab_models.addItems(item.chain)
            self.environment_status.setPlainText("Reviewed settings are saved. Check the inventory before editing.")

    def check_environment(self):
        if self.started is None and not self.jobs:
            self._job(lambda _: self.environment_discovery(self.local_state), self._show_environment)

    def _show_environment(self, environment):
        self.environment = environment
        self.coding_image.clear()
        self.verifier_image.clear()
        for item in environment.coding:
            self.coding_image.addItem(f"{item.description} · OpenCode {item.opencode} · {item.id}", item)
        self.verifier_image.addItem("File gates only", None)
        for item in environment.verifiers:
            self.verifier_image.addItem(f"Python {item.python} · pytest {item.pytest} · Ruff {item.ruff} · {item.id}", item)
        if not self.default_chain.text() and len(environment.models) == 1:
            self.default_chain.setText(environment.models[0])
        if self.settings:
            item = self.settings.settings
            for widget, value in ((self.coding_image, item.coding), (self.verifier_image, item.verifier)):
                index = next((i for i in range(widget.count()) if widget.itemData(i) == value), -1)
                if index >= 0:
                    widget.setCurrentIndex(index)
        self.environment_status.setPlainText("\n".join((
            *(f"{name}: {getattr(environment, name).path if getattr(environment, name) else 'Not detected'}"
              for name in ("git", "docker", "ollama")),
            f"Ollama loopback version: {environment.ollama_version or 'Unavailable'}",
            "Installed models: " + (", ".join(environment.models) or "None detected"),
            *environment.problems,
        )))

    def _environment_draft(self):
        found = self.environment
        if not found or not (found.git and found.docker and found.ollama_version and self.coding_image.currentData()):
            raise GateError("Check local inventory and select a supported coding image first.")
        return DesktopSettings(
            operator=self.operator.text().strip(), projects=self.projects_directory.text().strip(),
            controls=self.control_directory.text().strip(), git=found.git, docker=found.docker, ollama=found.ollama,
            ollama_version=found.ollama_version, coding=self.coding_image.currentData(),
            verifier=self.verifier_image.currentData(),
            chain=tuple(item.strip() for item in self.default_chain.text().split(",") if item.strip()),
        )

    def save_environment(self):
        origin = self._paths()
        if not self._available(origin):
            return
        try:
            settings = self._environment_draft()
            settings.validate_paths()
        except (ValueError, OSError) as exc:
            self.environment_status.setPlainText(redact(str(exc))[:1024])
            return
        found, digest = self.environment, fingerprint(settings)
        verifier = settings.verifier.id if settings.verifier else "File gates only"
        detail = (f"Identity: {settings.operator}\nProjects: {settings.projects}\nControl: {settings.controls}\n"
                  f"Git: {settings.git.path}\nDocker: {settings.docker.path}\n"
                  f"Ollama loopback: {settings.ollama_version}\n"
                  f"Coding image: {settings.coding.id}\nOpenCode: {settings.coding.opencode}\n"
                  f"Verifier: {verifier}\nModel chain: {', '.join(settings.chain)}\n\nReview digest: {digest}")
        if self._confirm("Review local environment settings", detail) and self._available(origin):
            try:
                if self._environment_draft() != settings or found != self.environment:
                    raise GateError("The environment changed while reviewing. Review the current values.")
            except ValueError as exc:
                self.environment_status.setPlainText(redact(str(exc))[:1024])
                return
            def save(_):
                return self.settings_store.save(settings, digest, settings.decision("environment"), found)
            self._job(save, self._environment_saved)

    def _environment_saved(self, record):
        self.settings = record
        self.lab_models.clear()
        self.lab_models.addItems(list(self.environment.models))
        self.environment_status.setPlainText("Environment saved. Open a project or create an experiment to continue.")
        self._home_state()

    @staticmethod
    def _tab(parent, name, *, scroll=False):
        page = QWidget()
        if scroll:
            wrapper = QScrollArea()
            wrapper.setWidgetResizable(True)
            wrapper.setWidget(page)
            parent.addTab(wrapper, name)
        else:
            parent.addTab(page, name)
        return QVBoxLayout(page)

    @staticmethod
    def _title(layout, title, detail):
        heading = QLabel(title)
        heading.setProperty("title", True)
        layout.addWidget(heading)
        guidance = QLabel(detail)
        guidance.setWordWrap(True)
        layout.addWidget(guidance)

    @staticmethod
    def _buttons(*items):
        layout = QGridLayout()
        for index, (label, action) in enumerate(items):
            button = QPushButton(label)
            button.clicked.connect(action)
            layout.addWidget(button, index // 3, index % 3)
        return layout

    @staticmethod
    def _advanced(parent, controls, label):
        panel = QWidget()
        panel.setLayout(controls)
        panel.hide()
        button = QPushButton(label)
        button.setCheckable(True)
        button.toggled.connect(panel.setVisible)
        parent.addWidget(button)
        parent.addWidget(panel)

    @staticmethod
    def _text(layout, editable=False):
        widget = QPlainTextEdit()
        widget.setReadOnly(not editable)
        layout.addWidget(widget)
        return widget

    def _path_row(self, field, folder):
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(field)
        browse = QPushButton("Browse…")
        browse.clicked.connect(lambda: self._browse(field, folder))
        layout.addWidget(browse)
        return row

    def _browse(self, field, folder):
        origin = self._paths()
        if not self._available(origin):
            return
        choice = (QFileDialog.getExistingDirectory(self) if folder
                  else QFileDialog.getOpenFileName(self, filter="JSON (*.json)")[0])
        if choice and self._available(origin):
            field.setText(choice)

    def _paths(self):
        return Path(self.repository.text()).absolute(), Path(self.configuration.text()).absolute()

    def _available(self, origin):
        return self.started is None and not self.jobs and origin == self._paths()

    def _invalidate_preview(self):
        self.preview = self.approved = self.preview_origin = None
        self.inspection_run = None

    def _project_changed(self):
        if self.execution_fields is not None:
            for field, value in zip((self.repository, self.configuration), self.execution_fields, strict=True):
                with QSignalBlocker(field):
                    field.setText(value)
            return
        self._invalidate_preview()
        self.snapshot = None
        self.task_milestones = {}
        self.preferred_milestone = None
        self.tasks.setRowCount(0)
        self.plan_notice.clear()
        self.provider_report = None
        self.provider_details.clear()
        self.gate_details.clear()
        self.guided_origin = None
        self.guided_settings = None
        self.guided_launch.hide()
        self.guided_retry.hide()
        self.result_summary.setText("No candidate selected. Run a task or select a saved attempt.")
        self.result_diff.clear()

    def _service_job(self, operation, done, failed=None):
        root, cfg = self._paths()
        self._job(lambda send: operation(self.loader(root, cfg), send),
                  lambda result: done(result) if (root, cfg) == self._paths() else None, failed)

    def _job(self, operation, done, failed=None):
        job = Job(operation, done, failed)
        self.jobs.append(job)
        self.statusBar().showMessage("Working…")
        job.signals.event.connect(self._event, Qt.ConnectionType.QueuedConnection)
        job.signals.done.connect(self._done, Qt.ConnectionType.QueuedConnection)
        job.signals.failed.connect(self._failed, Qt.ConnectionType.QueuedConnection)
        self.pool.start(job)

    @Slot(object, object)
    def _done(self, job, result):
        if job in self.jobs:
            self.jobs.remove(job)
        self.statusBar().showMessage("Ready")
        job.done(result)

    @Slot(object, str)
    def _failed(self, job, reason):
        if job in self.jobs:
            self.jobs.remove(job)
        if job.failed is not None:
            job.failed(reason)
        self.events.appendPlainText(reason)
        self.statusBar().showMessage(reason)

    @staticmethod
    def _show(widget, value):
        widget.setPlainText(json.dumps(value, default=json_value, indent=2))

    @Slot(object)
    def _event(self, event):
        row = event.model_dump(mode="json")
        category = row["kind"].replace("_", " ").capitalize()
        detail = redact(row.get("text") or "")[:2048]
        self.events.appendPlainText(f"{category}: {detail}" if detail else category)

    def _confirm(self, title, explanation):
        return QMessageBox.question(self, title, explanation) == QMessageBox.StandardButton.Yes

    def _decision(self, purpose):
        if self.settings:
            name = self.settings.settings.operator
            if self._confirm(purpose, f"Record this decision as {name}?"):
                return self.settings.settings.decision("authorization")
            return None
        reviewer, yes = QInputDialog.getText(self, purpose, "Reviewer or operator identity")
        if not yes or not reviewer.strip():
            return None
        reference, yes = QInputDialog.getText(self, purpose, "Independent authorization reference")
        if yes and reference.strip():
            return Review(reviewer=reviewer.strip(), reference=reference.strip())
        return None

    def inspect(self):
        root, _ = self._paths()
        self._job(lambda _: inspect_repository(root), lambda result: self._show(self.project_status, result))

    def _fields(self, title, labels):
        authoring = title in ("Draft task", "Edit task")
        view = ProjectRuntime(self._paths()[0]).view() if authoring else None
        if view:
            milestones = tuple(item.id for item in view.plan.milestones)
            labels = tuple((key, label, tuple(dict.fromkeys((default, *milestones)))
                            if default in milestones else (("", *milestones) if len(milestones) > 1 else milestones))
                           if key == "milestone"
                           else (key, label, default) for key, label, default in labels)
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(640, 450)
        form = QFormLayout(dialog)
        widgets = {}
        draft_key = (self._paths(), title)
        previous = self.form_drafts.get(draft_key, {})
        for key, label, default in labels:
            if isinstance(default, tuple):
                widget = QComboBox(dialog)
                widget.addItems(default)
                if key in previous:
                    widget.setCurrentText(previous[key])
            else:
                widget = QLineEdit(previous.get(key, default), dialog)
            widgets[key] = widget
            widget.setObjectName(key)
            if title == "Edit task" and key == "id":
                widget.setReadOnly(True)
            form.addRow(label, widget)
        error = QLabel()
        error.setObjectName("fieldErrors")
        error.setProperty("formError", True)
        error.setWordWrap(True)
        form.addRow(error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        def values():
            return {key: (widget.currentText() if isinstance(widget, QComboBox) else widget.text().strip())
                    for key, widget in widgets.items()}

        def validate():
            if view:
                try:
                    task_from_form(values(), view, self.editing_task)
                except TaskFormError as exc:
                    error.setText(str(exc))
                    for key, widget in widgets.items():
                        widget.setProperty("invalid", key in exc.fields)
                        widget.style().unpolish(widget)
                        widget.style().polish(widget)
                    if first := next((widgets[key] for key in exc.fields if key in widgets), None):
                        first.setFocus()
                    return
            dialog.accept()

        buttons.accepted.connect(validate)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        self.form_drafts[draft_key] = values()
        return self.form_drafts[draft_key]

    def _projects_list(self, rows):
        self.saved_projects.clear()
        self.workbench_projects.clear()
        for row in rows:
            self.saved_projects.addItem(row["repo"], row)
            item = QListWidgetItem(self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon),
                                   f"{Path(row['repo']).name}\n{row['repo']}")
            item.setData(Qt.ItemDataRole.UserRole, row["repo"])
            self.workbench_projects.addItem(item)
        self.project_empty.setVisible(not rows)
        if rows:
            selected = self.saved_selection("project")
            self.workbench_projects.setCurrentRow(next((i for i, row in enumerate(rows) if row["repo"] == selected), 0))
        self.home_recent.setText("Recent projects\n" + "\n".join(row["repo"] for row in rows[:5])
                                 if rows else "No saved projects yet.")

    def remember_project(self):
        root, cfg = self._paths()
        configuration = cfg if self.configuration.text() else None
        self._job(lambda _: self.library.remember(root, configuration), self._projects_list)

    def open_project(self):
        row = self.saved_projects.currentData()
        if row and self._available(self._paths()):
            self.preview = self.approved = self.snapshot = None
            self.repository.setText(row["repo"])
            self.configuration.setText(row.get("config") or "")
            self.tasks.setRowCount(0)
            self.inspect()
            if row.get("config"):
                self.refresh()

    def open_repository(self):
        origin = self._paths()
        if not self._available(origin):
            return
        folder = QFileDialog.getExistingDirectory(self, "Open existing project repository")
        if not folder or not self._available(origin):
            return
        root = Path(folder)

        def find(_):
            report = inspect_repository(root)
            if not report.valid or report.error or Path(report.git_root) != root:
                raise GateError(report.error or "Select the top-level directory of a supported repository.")
            known = next((item["config"] for item in self.library.entries() if Path(item["repo"]) == root), None)
            return root, known

        def display(found):
            if self._available(origin):
                repo, config = found
                self.repository.setText(str(repo))
                self.configuration.setText(config or "")
                self.inspect()
                if config:
                    self.refresh()

        self._job(find, display)

    def new_experiment(self):
        from .experiment_dialog import ExperimentDialog

        origin = self._paths()
        if not self.settings or not self._available(origin) or self.experiment_dialog is not None:
            return
        dialog = ExperimentDialog(self, self.settings, lambda ui, spec: self._submit_experiment(origin, ui, spec))
        self.experiment_dialog = dialog
        dialog.finished.connect(lambda _: setattr(self, "experiment_dialog", None))
        dialog.open()

    def _submit_experiment(self, origin, dialog, spec):
        if not self._available(origin) or spec is None or dialog.record != self.settings:
            dialog.failed("Project or environment changed. Open the experiment review again.")
            return
        approved = self.settings
        digest = fingerprint(spec)
        decisions = ExperimentDecisions.for_environment(approved.settings)
        dialog.setEnabled(False)

        def create(_):
            if self.settings_store.load() != approved:
                raise GateError("Saved environment changed. Review the current settings before setup.")
            return setup_experiment(spec, approved.settings, digest, decisions)

        self._job(create, lambda result: self._experiment_ready(origin, dialog, spec.name, result), dialog.failed)

    def _experiment_ready(self, origin, dialog, title, result):
        dialog.accept()
        if not self._available(origin):
            return
        root, config = result
        self.repository.setText(str(root))
        self.configuration.setText(str(config))
        self.guided_origin = self._paths()
        self.guided_settings = dialog.record
        self.home_latest.setText(f"Latest experiment: {title} · setup approved")
        self.mode.setCurrentIndex(self.mode.findData("step"))
        self.remember_project()
        self._navigate("Execution")
        self.execution_decision.setText("Setup approved. Preparing an exact launch preview.")
        self._service_job(lambda service, _: service.prepare("step", task=TASK), self._show_preview,
                          lambda reason: self.execution_decision.setText(f"Setup saved. Preview blocked: {reason}"))

    def create_disposable(self):
        origin = self._paths()
        if not self._available(origin):
            return
        folder = QFileDialog.getExistingDirectory(self, "Parent directory for a new disposable lab")
        if (folder and self._available(origin)
                and self._confirm("Create disposable lab", "Create a new local fixture repository and runtime?")
                and self._available(origin)):
            self._job(lambda _: disposable(Path(folder)),
                      lambda root: self._disposable_ready(root) if self._available(origin) else None)

    def _disposable_ready(self, root):
        self.repository.setText(str(root))
        self.configuration.clear()
        self.preview = self.approved = self.snapshot = None
        self._job(lambda _: self.library.remember(root, None), self._projects_list)
        self.inspect()

    def draft_milestone(self):
        origin = self._paths()
        if not self._available(origin):
            return
        values = self._fields("Draft milestone", (("id", "Milestone ID", ""), ("title", "Title", "")))
        if values and self._available(origin):
            self._draft(lambda view=None: Milestone(**values))

    def draft_task(self):
        self._task_form()

    def edit_task(self):
        if not self._available(self._paths()):
            return
        item = self.tasks.item(self.tasks.currentRow(), 0)
        if item is None:
            self.plan_notice.setText("Select the task to edit.")
            return
        try:
            task = ProjectRuntime(self._paths()[0]).view().task(item.text())
        except (ValueError, OSError) as exc:
            self.plan_notice.setText("Open the current project plan and select a task.")
            self.events.appendPlainText(redact(str(exc))[:1024])
            return
        self._task_form(task)

    def _task_form(self, existing=None):
        origin = self._paths()
        if not self._available(origin):
            return
        styles = ("File digest", "Ruff", "Pytest and Ruff")
        title = "Edit task" if existing else "Draft task"
        if existing:
            style = next((name for name in styles if gate_declarations(name) == existing.gates), None)
            if not style or len(existing.acceptance) != 1:
                self.plan_notice.setText("This task has custom gates or multiple criteria. Use the reviewed plan editor.")
                return
            styles = (style, *(name for name in styles if name != style))
            if self.form_drafts.get((origin, title), {}).get("id") != existing.id:
                self.form_drafts.pop((origin, title), None)
        labels = (
            ("id", "Task ID", ""), ("milestone", "Milestone ID", self.milestones.currentText()),
            ("title", "Title", ""), ("objective", "Objective", ""), ("spec", "Specification reference", "AGENTS.md"),
            ("depends_on", "Prerequisite IDs, comma separated", ""),
            ("scope", "Exact file write scope, comma separated", "note.txt"),
            ("acceptance", "Acceptance criterion", ""),
            ("style", "Machine gate declarations", styles),
        )
        if existing:
            defaults = existing.model_dump()
            defaults.update({key: ", ".join(defaults[key]) for key in ("scope", "depends_on", "acceptance")})
            labels = tuple((key, label, defaults.get(key, default)) for key, label, default in labels)
        self.editing_task = existing
        try:
            values = self._fields(title, labels)
        except (ValueError, OSError) as exc:
            self.plan_notice.setText("Open an initialized project before authoring a task.")
            self.events.appendPlainText(redact(str(exc))[:1024])
            return
        finally:
            self.editing_task = None
        if values and self._available(origin):
            def authored(view=None):
                if view and existing and view.task(existing.id) != existing:
                    raise GateError("The selected task changed while editing.")
                return task_from_form(values, view, existing)
            self._draft(authored)

    def _draft(self, build):
        origin = self._paths()
        if not self._available(origin):
            return
        root, _ = origin

        def preview(_):
            project = ProjectRuntime(root)
            view = project.view()
            proposal = draft(project, build(view), expected=view.version)
            return proposal, project.preview(proposal)

        self._job(preview, lambda result: self._approve_plan(origin, *result),
                  lambda reason: self._plan_failed(origin, reason))

    def _plan_failed(self, origin, reason):
        if self._available(origin):
            message = ("Check prerequisites for a dependency cycle." if "Dependency cycle" in reason else
                       reason.split("\n", 1)[0][:220])
            self.plan_notice.setText(f"Plan change could not be saved. {message} Reopen the form to correct the draft.")

    def _approve_plan(self, origin, proposal, preview):
        if not self._available(origin):
            return
        root, _ = origin
        self._show(self.project_status, preview)
        changed_ids = set(preview["tasks"]["added"]) | set(preview["tasks"]["changed"])
        detail = "\n\n".join(
            f"{task.id} · {task.title}\n{task.objective}\n"
            f"Prerequisites: {', '.join(task.depends_on) or 'None'}\n"
            f"Scope: {', '.join(task.scope)}\nAcceptance: {', '.join(task.acceptance)}"
            for task in proposal.plan.tasks if task.id in changed_ids
        )
        if self._confirm("Approve exact runtime plan revision", f"Revision {proposal.base_revision} → "
                         f"{proposal.plan.revision}\n{preview['digest']}\n\n{detail}"):
            decision = self._decision("Plan approval") if self._available(origin) else None
            if decision and self._available(origin):
                def complete(revision):
                    if not self._available(origin):
                        return
                    for title in ("Draft milestone", "Draft task", "Edit task"):
                        self.form_drafts.pop((origin, title), None)
                    message = (f"Plan revision {proposal.plan.revision} approved and recorded (event {revision}). "
                               "In Projects, configure the task's gates. Then approve the task in Plan and open Execution.")
                    self.project_status.setPlainText(message)
                    self.plan_notice.setText(message)
                    self.statusBar().showMessage("Plan recorded. Review gate approvals for this revision.")
                    if changed_ids:
                        self.preferred_milestone = next(task.milestone for task in proposal.plan.tasks
                                                        if task.id in changed_ids)
                    self.refresh()
                self._job(lambda _: ProjectRuntime(root).apply(
                    proposal, confirmed=True, digest=preview["digest"], decision=decision,
                ).version, complete, lambda reason: self._plan_failed(origin, reason))
        else:
            self.plan_notice.setText("Plan approval declined. Reopen the form to review the retained draft.")

    def configure_project(self):
        origin = self._paths()
        if not self._available(origin):
            return
        root, _ = origin
        settings = self.settings.settings if self.settings else None
        verifier = settings.verifier if settings else None
        values = self._fields("Create approved scheduler configuration", (
            ("task", "Task ID (current runtime plan)", ""),
            ("docker", "External Docker executable path", settings.docker.path if settings else ""),
            ("coding", "Approved coding image ID", settings.coding.id if settings else ""),
            ("models", "Installed model names in chain order", ", ".join(settings.chain) if settings else
             self.lab_models.currentText()),
            ("reads", "Additional exact approved read paths", ""),
            ("file", "File gate target", "note.txt"), ("hash", "Expected SHA-256 for file gate", ""),
            ("verifier", "Approved verifier image ID for command gates", verifier.id if verifier else ""),
            ("python", "Verifier Python version", verifier.python if verifier else "3.12.16"),
            ("pytest", "Verifier pytest version", verifier.pytest if verifier else "9.2.0"),
            ("ruff", "Verifier Ruff version", verifier.ruff if verifier else "0.17.6"),
            ("inputs", "Exact command input files, comma separated", ""),
            ("tests", "Trusted subprocess pytest node IDs, comma separated", ""),
        ))
        if not values or not self._available(origin):
            return
        name = self.configuration.text()
        if not name and settings:
            identity = sha256(str(root).casefold().encode()).hexdigest()[:20]
            name = str(Path(settings.controls) / ("project-" + identity) / "scheduler.json")
        elif not name:
            name, _ = QFileDialog.getSaveFileName(self, filter="JSON (*.json)")
        if name and self._available(origin):
            def preview(_):
                view = ProjectRuntime(root).view()
                return (view.plan.revision, view.baseline_sha), view.task(values["task"])

            self._job(preview, lambda result: self._approve_configuration(origin, values, Path(name), *result))

    def _approve_configuration(self, origin, values, name, revision, task):
        if not self._available(origin):
            return
        root, _ = origin
        display = "\n".join(f"{key}: {value}" for key, value in values.items() if value)
        if not self._confirm("Review local execution configuration",
                             f"Revision {revision[0]}, baseline {revision[1]}\n"
                             f"Write scope: {', '.join(task.scope)}\n"
                             f"Required gates: {', '.join(gate.id for gate in task.gates if gate.required)}\n\n{display}"):
            return
        decision = self._decision("Independent gate and scoped capability approval") if self._available(origin) else None
        if decision and self._available(origin):
            def save(_):
                if self.settings and name.parent.parent == Path(self.settings.settings.controls):
                    name.parent.mkdir(mode=0o700, exist_ok=True)
                return configure(ProjectRuntime(root), values["task"], values, decision, name, expected=revision)
            self._job(save,
                      lambda path: self._configured_project(path) if self._available(origin) else None)

    def _configured_project(self, path):
        self.form_drafts.pop((self._paths(), "Create approved scheduler configuration"), None)
        self.configuration.setText(str(path))
        self.remember_project()
        self.refresh()

    def onboard(self):
        origin = self._paths()
        root, _ = origin
        if (self._available(origin) and self._confirm("Connect repository", f"Create AgentForge integration in {root}?")
                and self._available(origin)):
            self._job(lambda _: initialize_repository(root, confirmed=True),
                      lambda result: self._show(self.project_status, result))

    def initialize(self):
        origin = self._paths()
        root, _ = origin
        if (self._available(origin)
                and self._confirm("Initialize runtime", f"Initialize the persisted runtime from the approved plan in {root}?")
                and self._available(origin)):
            def initialize(_):
                view = ProjectRuntime(root).initialize(confirmed=True)
                return {"project": view.project_id, "revision": view.plan.revision, "baseline": view.baseline_sha}

            self._job(initialize, lambda result: self._show(self.project_status, result))

    def refresh(self):
        def summarize(view, snapshot):
            states = {key: state.model_dump(mode="json") for key, state in view.tasks.items()}
            graph = {task.id: (task.milestone, task.depends_on, task.title, task.objective) for task in view.plan.tasks}
            return snapshot, graph, states

        def collect(service, _):
            return summarize(service.runtime.view(), service.dry_run())

        def render(result):
            self.snapshot, self.task_milestones, self.task_states = result
            selected = self.preferred_milestone or self.milestones.currentText()
            self.preferred_milestone = None
            self.milestones.clear()
            self.milestones.addItems([item.milestone_id for item in self.snapshot["milestones"]])
            if selected:
                self.milestones.setCurrentText(selected)
            self.render_tasks()
            self.overview.setPlainText(self._summary(self.snapshot))
            current = self.snapshot.get("current")
            if current and current.candidate and current.request:
                status = self.task_states[current.task]["state"]
                if status == "ACCEPTED":
                    self.home_latest.setText(f"Latest project result: {current.task} · accepted")
                    self.result_summary.setText(f"Independently accepted · {current.candidate.sha}\n"
                                                f"Candidate folder: {current.request.owned.root}\n"
                                                "The original branch remains at its baseline.")

        if self.configuration.text():
            self._service_job(collect, render)
        else:
            origin = self._paths()

            def read_plan(_):
                view = ProjectRuntime(origin[0]).view()
                return summarize(view, {"project": view.project_id, "revision": view.plan.revision,
                                        "baseline": view.baseline_sha, "next": next_task(view),
                                        "tasks": readiness(view), "milestones": progress(view)})

            self._job(read_plan, lambda result: render(result) if origin == self._paths() else None)

    def render_tasks(self):
        if self.snapshot is None:
            return
        milestone = self.milestones.currentText()
        entries = [item for item in self.snapshot["tasks"] if self.task_milestones[item.task_id][0] == milestone]
        self.tasks.setRowCount(len(entries))
        for row, item in enumerate(entries):
            gates = self.task_states[item.task_id]["gates"]
            values = (
                item.task_id, ", ".join(self.task_milestones[item.task_id][1]), item.state,
                ", ".join(f"{key} {gate['outcome']}" for key, gate in sorted(gates.items())),
                ", ".join(item.reasons),
            )
            values = (values[0], self.task_milestones[item.task_id][2], *values[1:])
            for column, value in enumerate(values):
                self.tasks.setItem(row, column, QTableWidgetItem(value))
        self.tasks.resizeColumnsToContents()
        selected = next((item for item in self.snapshot["milestones"] if item.milestone_id == milestone), None)
        if selected:
            self.progress.setText(
                f"Decomposition {selected.decomposition.completed}/{selected.decomposition.total} approved   "
                f"Execution {selected.required_execution.completed}/{selected.required_execution.total} accepted"
            )

    def _task_details(self):
        item = self.tasks.item(self.tasks.currentRow(), 0)
        detail = self.task_milestones.get(item.text()) if item else None
        self.task_details.setText(detail[3] if detail else "")

    @staticmethod
    def _summary(snapshot):
        return (f"Project {snapshot['project']} · Revision {snapshot['revision']}\n"
                f"Baseline {snapshot['baseline']}\n"
                f"Next ready task: {snapshot['next'] or 'None'}\n"
                + "\n".join(f"{row.task_id} · {row.state}"
                            + (" · " + ", ".join(row.reasons) if row.reasons else "")
                            for row in snapshot["tasks"]))

    def ready(self):
        origin = self._paths()
        if not self._available(origin):
            return
        item = self.tasks.item(self.tasks.currentRow(), 0)
        task = item.text() if item else None
        decision = self._decision("Approve selected task") if task else None
        if decision and self._available(origin):
            self._service_job(lambda service, _: service.authorize_task(task, decision), lambda _: self.refresh())

    def load_profiles(self):
        origin = self._paths()
        if not self._available(origin):
            return
        _, path = origin
        self._job(lambda _: SchedulerFiles.model_validate_json(path.read_bytes()),
                  lambda files: self._load_editor(path, files) if self._available(origin) else None)

    def _load_editor(self, path, files):
        self.editor_source, self.editor_files = path, files
        self.profile_editor.setPlainText(files.schedule.profiles.model_dump_json(indent=2))

    def toggle_profiles(self):
        self.profile_editor.setVisible(self.profile_editor.isHidden())

    def edit_profile(self):
        origin = self._paths()
        if not self._available(origin):
            return
        if not self.editor_files:
            self.statusBar().showMessage("Load a scheduler configuration first.")
            return
        if self.editor_files.schedule.task_profiles:
            self.statusBar().showMessage("Use Create scheduler configuration to review a task's profiles.")
            return
        current = self.editor_files.schedule.profiles
        chain = self.editor_files.schedule.chain
        name, ok = QInputDialog.getItem(self, "Edit profile", "Profile", list(current.profiles), editable=False)
        if not ok or not self._available(origin):
            return
        profile = current.profiles[name]
        values = self._fields("Profile and chain", (
            ("model", "Approved installed model", profile.model or ""),
            ("max_attempts", "Maximum attributable attempts", str(profile.max_attempts)),
            ("timeout_seconds", "Timeout seconds", str(profile.timeout_seconds)),
            ("context_bytes", "Prompt byte limit", str(profile.context_bytes)),
            ("output_bytes", "Output byte limit", str(profile.output_bytes)),
            ("chain", "Ordered profile IDs, comma separated", ", ".join(current.chains[chain].profiles)),
        ))
        if values:
            try:
                document = current.model_dump(mode="json")
                document["chains"][chain]["profiles"] = [part.strip() for part in values.pop("chain").split(",")]
                document["profiles"][name].update({
                    key: (value if key == "model" else float(value) if key == "timeout_seconds" else int(value))
                    for key, value in values.items()
                })
                edited = Profiles.model_validate_json(json.dumps(document))
                self.profile_editor.setPlainText(edited.model_dump_json(indent=2))
                if self._available(origin):
                    self.save_profiles()
            except ValueError as exc:
                self.statusBar().showMessage(redact(str(exc))[:512])

    def save_profiles(self):
        origin = self._paths()
        root, configuration = origin
        if (not self._available(origin) or self.editor_source != configuration or configuration.is_relative_to(root)
                or not self.editor_files or self.editor_files.schedule.task_profiles
                or not self._confirm("Save local configuration", f"Save the edited scheduler settings to {configuration}?")
                or not self._available(origin)):
            return
        edited = self.profile_editor.toPlainText()
        original = self.editor_files

        def save(_):
            service = self.loader(root, configuration)
            snapshot = service.dry_run()
            active = snapshot["current"]
            if active and (active.stage != "stopped" or service.runtime.view().tasks[active.task].state
                           in ("VERIFYING", "REVIEW_REQUIRED")):
                raise ValueError("Reconcile or review the current attempt before changing profile settings.")
            current = SchedulerFiles.model_validate_json(configuration.read_bytes())
            if current != original:
                raise ValueError("The local configuration changed. Reload before saving.")
            profiles = Profiles.model_validate_json(edited)
            for name, profile in profiles.profiles.items():
                previous = current.schedule.profiles.profiles.get(name)
                if profile.approvals != (previous.approvals if previous else ()):
                    raise ValueError("Changing capability approval requires a separately reviewed local configuration.")
            schedule = current.schedule.model_copy(update={"profiles": profiles})
            saved = current.model_copy(update={"schedule": schedule})
            DockerBackend._store(configuration, saved.model_dump(mode="json"))
            return saved
        self._invalidate_preview()
        self._job(save, lambda files: self._load_editor(configuration, files) if self._available(origin) else None)

    def discover(self):
        def discover_local(service, _):
            result = {}
            for name in service.schedule.profiles.chains[service.schedule.chain].profiles:
                profile = service.schedule.profiles.profiles[name].profile(name)
                endpoints = [entry.grant.scope for entry in profile.approvals
                             if entry.grant.capability == "shell_network"]
                if profile.provider != "opencode" or not profile.model or len(endpoints) != 1:
                    result[name] = {"status": "exact local model and relay approval required"}
                    continue
                try:
                    model = observe_identity(endpoints[0], profile.model.removeprefix("ollama/"))
                    result[name] = {"inventory": model, "configured": profile,
                                    "status": "workspace containment verified during an approved run"}
                except (OSError, ValueError) as exc:
                    result[name] = {"status": "unavailable", "reason": redact(str(exc))[:512]}
            return result

        self._service_job(discover_local, lambda result: self._show(self.profile_status, result))

    def preflight(self):
        item = self.tasks.item(self.tasks.currentRow(), 0)
        if item:
            task = item.text()
            self._service_job(lambda service, _: service.preflight(task),
                              lambda result: self._show(self.profile_status, result))

    def prepare(self):
        if not self._available(self._paths()):
            return
        mode = self.mode.currentData()
        if mode == "dry":
            self._service_job(lambda service, _: service.dry_run(),
                              lambda output: self._show_text_result(self._summary(output)))
            return
        start = self.checkpoint.text().strip() or None
        self._service_job(lambda service, _: service.repair_hint(mode),
                          lambda sha: self._prepare_snapshot(mode, sha or start))

    def _prepare_snapshot(self, mode, start):
        origin = self._paths()
        if not self._available(origin):
            return
        if start:
            self.checkpoint.setText(start)
            if not self._confirm("Confirm exact repair checkpoint", start):
                return
        decision = self._decision("Approve repair or composition snapshot") if start and self._available(origin) else None
        if not self._available(origin) or (start and decision is None):
            return
        self._service_job(lambda service, _: service.prepare(mode, start=start, repair=decision), self._show_preview)

    def _show_preview(self, record):
        self.preview, self.approved = record, None
        self.inspection_run = None
        self.preview_origin = self._paths()
        self.execution_panels.setCurrentIndex(0)
        request = record.request
        self.guided_launch.setVisible(self.guided_origin == self._paths() and record.stage == "prepared")
        self.guided_retry.setVisible(self.guided_origin == self._paths() and record.classification == "candidate_failure")
        if request and record.stage == "prepared":
            manifest = json.loads(record.prompt)
            details = (f"Task {request.task_id}\nProfile {request.profile.id} · {request.profile.model or 'Controlled'}\n"
                       f"Plan revision {request.candidate.plan_revision}\nBaseline {request.candidate.baseline_sha}\n"
                       f"Snapshot {request.candidate.sha}\nWrite scope: {', '.join(request.scope)}\n"
                       f"Context digest {request.context_digest}\n"
                       f"Dependencies: {', '.join(name for name, _ in request.dependencies) or 'None'}\n"
                       f"Time limit {request.profile.limits.timeout:g}s · "
                       f"Output limit {request.profile.limits.output_bytes} bytes\n"
                       f"Objective: {manifest.get('objective', '')}\n")
            if record.approval:
                details += (f"\nCoding image {record.approval.image}\nToolchain {record.approval.toolchain_digest}\n"
                            f"Model digest {record.approval.identity.digest}\nExpires {record.approval.expires.isoformat()}\n"
                            f"Gate approval digest {record.approval.gate_approval_digest}\n"
                            f"Approval digest {fingerprint(record.approval)}")
            self.execution_details.setPlainText(details)
            self.execution_decision.setText("Review the exact preview and approve it before Start.")
        else:
            status = {"verification_passed": "Required gates passed. Review the candidate in Results.",
                      "candidate_failure": "A required gate failed. Review the prior candidate before repairing it.",
                      "uncertain": "Execution requires reconciliation before reuse.",
                      "cancelled": "Execution cancelled."}.get(record.classification, "Attempt stopped. Inspect its evidence.")
            if request and record.candidate:
                self.execution_details.setPlainText(f"{status}\n\nTask: {record.task}\n"
                                                    f"Candidate: {record.candidate.sha}\n"
                                                    f"Candidate folder: {request.owned.root}\n"
                                                    f"Changed files: {', '.join(record.paths) or 'None'}")
            else:
                self._show(self.execution_details, record)
            self.execution_decision.setText(status)

    def prepare_guided_repair(self):
        origin = self._paths()
        prior = self.preview
        if (not self._available(origin) or origin != self.guided_origin or not self.guided_settings
                or prior is None or prior.classification != "candidate_failure" or prior.candidate is None):
            return
        sha = prior.candidate.sha
        if (not self._confirm("Review repair snapshot",
                              f"Use the exact failed candidate {sha} and authenticated gate diagnostics for repair?")
                or not self._available(origin) or self.preview is not prior):
            return
        settings = self.guided_settings
        decision = settings.settings.decision("repair")
        self.guided_retry.hide()

        def prepare(service, _):
            if self.settings_store.load() != settings or service.attempt_record(prior.id) != prior:
                raise GateError("Saved settings or the failed attempt changed. Review the repair again.")
            service.authorize_task(prior.task, decision)
            return service.prepare("step", task=prior.task, start=sha, repair=decision)

        def failed(reason):
            self.guided_retry.show()
            self.execution_decision.setText(reason)

        self._service_job(prepare, self._show_preview, failed)

    def advanced_preview(self):
        if self.preview:
            self._show(self.execution_details, self.preview)

    def approve(self):
        record, origin = self.preview, self.preview_origin
        if (record is None or record.approval is None or record.stage != "prepared" or not self._available(origin)):
            return
        digest = fingerprint(record.approval)
        if (self._confirm("Approve exact local execution", f"Authorize this task, model and snapshot?\n{digest}")
                and self._available(origin) and self.preview is record):
            self.approved = digest
            self.execution_decision.setText("Exact preview approved. Start will consume it once.")

    def approve_and_start(self):
        self.approved = None
        self.approve()
        if self.approved:
            self.execute()

    def execute(self):
        origin = self.preview_origin
        if not self.approved or self.preview is None or not self._available(origin):
            return
        record, digest = self.preview, self.approved
        self.approved = None
        self.guided_launch.hide()
        approved_settings = self.guided_settings if origin == self.guided_origin else None

        def run(service, emit, cancel):
            if approved_settings:
                if self.settings_store.load() != approved_settings:
                    raise GateError("Settings changed after experiment setup. Reopen the exact reviewed configuration.")
                approved_settings.settings.check_tools()
            return service.run(record.id, digest=digest, cancel=cancel, emit=emit)

        self._run_owned(origin, record.id, run)

    def _run_owned(self, origin, identifier, operation):
        self.execution_fields = self.repository.text(), self.configuration.text()
        self.execution_run = identifier
        self.started, self.cancel_event = monotonic(), Event()
        self.execution_decision.setText("Running the approved attempt. Cancel remains available.")
        self.events.clear()
        self.repository.setEnabled(False)
        self.configuration.setEnabled(False)
        cancellation = self.cancel_event
        self._job(lambda emit: operation(self.loader(*origin), emit, cancellation),
                  self._execution_done, self._execution_failed)

    def _release_execution(self):
        self.started, self.cancel_event = None, None
        self.execution_fields, self.execution_run = None, None
        self.repository.setEnabled(True)
        self.configuration.setEnabled(True)

    def _execution_failed(self, reason):
        self._release_execution()
        if self.guided_origin == self._paths() and self.preview and self.preview.stage == "prepared":
            self.guided_launch.show()
        self.execution_decision.setText(reason)
        self.refresh()

    def _execution_done(self, result):
        self._release_execution()
        self._show_preview(result)
        if self.guided_origin == self._paths() and result.classification == "verification_passed":
            self._navigate("Results")
            self.result_summary.setText("Required gates passed. Review the diff before recording independent acceptance.")
            self.show_diff()
        self.refresh()

    def update_elapsed(self):
        if self.started is not None and self.preview is not None and self.preview.request is not None:
            profile = self.preview.request.profile.id
            self.activity.setText(f"{self.preview.task}   {profile}   {self.preview.id}   "
                                  f"{monotonic() - self.started:.1f} s")
        else:
            self.activity.clear()

    def pause(self):
        self._service_job(lambda service, _: service.control("pause"), lambda _: self.refresh())

    def cancel(self):
        if self.cancel_event is not None:
            self.cancel_event.set()
        identifier = self.execution_run or (self.preview.id if self.preview is not None else None)
        if identifier is not None:
            self._service_job(lambda service, _: service.control("cancel", identifier), lambda _: self.refresh())

    def resume(self):
        origin = self._paths()
        if not self._available(origin):
            return
        record = self.preview or (self.snapshot or {}).get("current")
        decision = self._decision("Authorize resume") if record else None
        if decision and self._available(origin):
            candidate = record.candidate or record.request.candidate
            self._service_job(lambda service, _: service.resume(record.id, candidate.sha, decision), self._show_preview)

    def recover(self):
        self._restart("Reconcile interrupted execution", "recover")

    def reverify(self):
        self._restart("Authorize verification restart", "reverify")

    def _restart(self, purpose, method):
        origin = self._paths()
        if not self._available(origin):
            return
        record = self.preview or (self.snapshot or {}).get("current")
        decision = self._decision(purpose) if record else None
        if decision and self._available(origin):
            self._run_owned(origin, record.id, lambda service, _, cancel: (
                service.recover(record.id, decision) if method == "recover"
                else service.reverify(record.id, decision, cancel=cancel)
            ))

    def accept(self):
        origin = self._paths()
        if not self._available(origin):
            return
        record = self.preview or (self.snapshot or {}).get("current")
        if record:
            self._service_job(lambda service, _: (service.review(record.id), service.candidate_diff(record.id)),
                              lambda result: self._accept(origin, record, *result))

    def _accept(self, origin, record, ticket, diff):
        if not self._available(origin):
            return
        self._show(self.execution_details, {"candidate": record.candidate, "review_ticket": ticket})
        self.result_diff.setPlainText(diff)
        name = self.settings.settings.operator if self.settings else "Independent reviewer"
        detail = (f"Reviewer: {name}\nCandidate: {record.candidate.sha}\nReview ticket: {ticket.digest}\n"
                  "Required gates passed. Accepting records the decision only. The original branch will stay "
                  "at its baseline.")
        if not self._confirm("Record independent acceptance", detail):
            return
        if not self._available(origin):
            return
        decision = self.settings.settings.decision("independent-review") if self.settings else (
            self._decision("Independent acceptance")
        )
        if decision and self._available(origin):
            self._service_job(lambda service, _: service.review(record.id, ticket=ticket, decision=decision),
                              lambda _: self._result_accepted(record.candidate.sha))

    def _result_accepted(self, candidate):
        self.result_summary.setText(f"Independently accepted · {candidate}\n"
                                    "Create a separate local result branch to integrate this snapshot.")
        self.home_latest.setText(f"Latest experiment: independently accepted · {candidate[:12]}")
        self.refresh()

    def open_candidate(self):
        if identifier := self._display_run():
            def locate(service, _):
                record = service.attempt_record(identifier)
                service.candidate_diff(identifier)
                return service.worktrees._identity(record.request.owned)
            self._service_job(locate, lambda path: QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))))

    def preview_result_branch(self):
        origin = self._paths()
        if self._available(origin) and (identifier := self._display_run()):
            self._service_job(lambda service, _: preview_integration(service, identifier),
                              lambda item: self._approve_result_branch(origin, item),
                              lambda reason: self.result_summary.setText(reason))

    def _approve_result_branch(self, origin, item):
        if not self._available(origin):
            return
        digest = fingerprint(item)
        operator = self.settings.settings.operator if self.settings else "Independent reviewer"
        paths = "\n".join(item.paths)
        detail = (f"Reviewer: {operator}\nSource: {item.candidate}\nTarget branch: {item.target}\n"
                  f"Current target SHA: {item.target_sha or 'New branch'}\n"
                  f"Current checkout: {item.checked_out_branch} at {item.baseline}\n"
                  f"Affected files:\n{paths}\n\nApproval: {digest}")
        if self._confirm("Create local result branch", detail) and self._available(origin):
            decision = self.settings.settings.decision("integration") if self.settings else (
                self._decision("Local integration")
            )
            if decision and self._available(origin):
                self._service_job(lambda service, _: integrate_result(service, item, digest, decision),
                                  lambda sha: self.result_summary.setText(f"Local branch {item.target} created at {sha}."),
                                  lambda reason: self.result_summary.setText(reason))

    def show_evidence(self):
        identifier = self._display_run()
        if identifier:
            self._service_job(lambda service, _: [
                service.evidence.read(receipt) for receipt in service.attempt_record(identifier).receipts
            ],
                              self._show_gates)

    def _show_gates(self, results):
        self._show(self.gate_details, results)
        self.execution_panels.setCurrentIndex(1)
        self._navigate("Execution")

    def show_history(self):
        def display(rows):
            self._show(self.execution_details, rows)
            if rows:
                options = [f"{row['run']} · {row['classification'] or 'pending'}" for row in rows]
                chosen, ok = QInputDialog.getItem(self, "Inspect a saved attempt", "Attempt", options, editable=False)
                if ok:
                    self.inspection_run = chosen.split()[0]
                    self.execution_decision.setText(f"Inspecting attempt {self.inspection_run}.")

        self._service_job(lambda service, _: service.dry_run()["history"], display)

    def _display_run(self):
        record = self.preview or (self.snapshot or {}).get("current")
        return self.inspection_run or (record.id if record else None)

    def show_diagnostics(self):
        identifier = self._display_run()
        if identifier:
            self._service_job(lambda service, _: service.diagnostics(identifier),
                              self._show_provider)

    def _show_provider(self, result):
        self.provider_report = json.dumps(result, default=json_value, indent=2)
        self.provider_details.setPlainText(self.provider_report)
        self.execution_panels.setCurrentIndex(2)

    def copy_provider(self):
        if self.provider_report:
            QApplication.clipboard().setText(self.provider_report)

    def export_provider(self):
        self._export_report(self.provider_report)

    def show_diff(self):
        identifier = self._display_run()
        if identifier:
            self._service_job(lambda service, _: service.candidate_diff(identifier), self._show_candidate_diff)

    def _show_text_result(self, value):
        self.execution_details.setPlainText(value)
        self.execution_panels.setCurrentIndex(0)

    def _show_candidate_diff(self, value):
        self._show_text_result(value)
        self.result_diff.setPlainText(value)

    def copy_attempt(self):
        if identifier := self._display_run():
            QApplication.clipboard().setText(identifier)

    def show_comparison(self):
        def compare(service, _):
            rows = []
            for entry in service.dry_run()["history"]:
                diagnostic = service.diagnostics(entry["run"])
                usage = entry["usage"]
                rows.append({**entry, "duration_seconds": diagnostic.get("duration_seconds"),
                             "category": diagnostic["category"],
                             "usage": usage.model_dump() if usage else "Unknown"})
            return rows

        self._service_job(compare, lambda rows: self._show(self.comparison, rows))

    def lab_discover(self):
        if self._confirm("Check local model inventory", "Query the approved Ollama loopback inventory?"):
            self._job(lambda _: model_connection(True), self._lab_inventory)

    def _lab_controls(self):
        active = self.lab_cancel is not None
        ready = bool(self.lab_models.currentText() and self.lab_prompt.toPlainText().strip())
        self.lab_launch.setEnabled(ready and not active)
        self.lab_cancel_button.setEnabled(active)
        self.lab_hint.setText("Local request running." if active else
                              "Review the exact request before sending." if ready else
                              "Select a local model and enter a prompt to continue.")

    def _lab_inventory(self, inventory):
        self.lab_models.clear()
        self.lab_models.addItems([model.name for model in inventory.models])
        self._lab_show({"version": inventory.version, "status": inventory.problem or "Local inventory available",
                        "models": [model.name for model in inventory.models]})

    def lab_preview(self):
        model, prompt = self.lab_models.currentText(), self.lab_prompt.toPlainText()
        if model and prompt.strip() and self.lab_cancel is None:
            tokens, timeout = self.lab_tokens.value(), self.lab_timeout.value()
            self._job(lambda _: self.laboratory.preview(model, prompt, tokens=tokens, timeout=timeout), self._lab_approve)

    def _lab_approve(self, preview):
        def exact():
            return (self.lab_cancel is None and (self.lab_models.currentText(), self.lab_prompt.toPlainText(),
                     self.lab_tokens.value(), self.lab_timeout.value())
                    == (preview.identity.model, preview.prompt, preview.tokens, preview.timeout))

        if not exact():
            return
        digest = fingerprint(preview)
        if self._confirm("Authorize exact local chat", f"Send this text to {preview.identity.model} on loopback?\n"
                         f"\n{preview.prompt}\n\nBudget {preview.tokens} tokens, timeout {preview.timeout} s"
                         f"\nApproval {digest}") and exact():
            self.lab_cancel = Event()
            self._lab_controls()
            cancel = self.lab_cancel
            self._job(lambda _: self.laboratory.run(preview, digest, cancel), self._lab_complete,
                      self._lab_finished)

    def _lab_complete(self, result):
        self._lab_finished()
        report, response = result
        self._lab_show(report)
        if response:
            self.lab_result.appendPlainText("\n" + response)
        self.home_latest.setText(f"Latest experiment: {report.get('model', 'Local playground')} · {report['outcome']}")

    def _lab_finished(self, reason=None):
        self.lab_cancel = None
        self._lab_controls()

    def lab_stop(self):
        if self.lab_cancel is not None:
            self.lab_cancel.set()

    def lab_smoke(self):
        if self._confirm("Run agent fixture", "Run deterministic fake edits and verify them in a disposable repository?"):
            self._job(lambda _: self.laboratory.agent_smoke(), self._lab_show)

    def lab_history(self):
        self._job(lambda _: self.laboratory.history(), self._lab_show)

    def _lab_show(self, report):
        self.lab_report = json.dumps(report, default=json_value, indent=2)
        if isinstance(report, dict) and "outcome" in report or isinstance(report, list):
            records = report if isinstance(report, list) else [report]
            blocks = []
            for record in records:
                usage = record.get("usage") or {}
                usage_text = " / ".join(
                    str(usage[field]) if usage.get(field) is not None else "Unknown"
                    for field in ("input", "output")
                )
                labels = {"completed": "Completed", "empty": "Empty answer", "truncated": "Answer truncated",
                          "cancelled": "Cancelled", "provider_failure": "Provider failure"}
                outcome = labels.get(record["outcome"], record["outcome"].replace("_", " ").capitalize())
                blocks.append(
                    f"{record['kind'].replace('_', ' ').capitalize()} · {outcome}\n"
                    f"Model or provider: {record.get('model') or record.get('provider') or 'Unknown'}\n"
                    f"Duration: {record.get('duration', 'Unknown')} s\n"
                    f"Tokens in / out: {usage_text}\n"
                    f"Finish reason: {record.get('finish_reason') or 'Unknown'}\n"
                    f"Gates: {', '.join(record.get('gate_outcomes', [])) or 'None'}\n"
                    f"Experiment: {record['id']}"
                    + (f"\n{record['detail']}" if record.get("detail") else "")
                )
            self.lab_result.setPlainText("\n\n".join(blocks) or "No recorded laboratory experiments.")
        else:
            self.lab_result.setPlainText(self.lab_report)

    def lab_copy(self):
        if self.lab_report:
            QApplication.clipboard().setText(self.lab_report)

    def lab_export(self):
        self._export_report(self.lab_report)

    def _export_report(self, report):
        if report:
            path, _ = QFileDialog.getSaveFileName(self, filter="JSON (*.json)")
            if path:
                def export(_):
                    with Path(path).open("x", encoding="utf-8") as file:
                        file.write(report + "\n")

                self._job(export, lambda _: self.statusBar().showMessage("Report saved"))

    def closeEvent(self, event):
        if self.started is not None or self.lab_cancel is not None or (
            self.workflow_dialog and self.workflow_dialog.active
        ):
            self.statusBar().showMessage("Wait for the active attempt or cancel it before closing.")
            event.ignore()
        else:
            event.accept()


def launch(repository: Path, configuration: Path | None) -> int:
    application = QApplication.instance() or QApplication(["AgentForge"])
    window = Desktop(repository, configuration)
    window.show()
    return application.exec()
