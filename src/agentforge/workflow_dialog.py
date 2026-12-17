"""Autonomous sessions in the existing AgentForge desktop."""

import json
from pathlib import Path
from threading import Event

from .development_package import GateInventory, scan
from .development_session import source_snapshot
from .gate_engine import redact
from .gate_spec import GateError, fingerprint
from .inference import InferenceSession
from .operator_profiles import NATIVE_IMAGE, OperatorProfiles
from .workflow import (
    Disposition,
    Proposal,
    Workflow,
    _read,
    compile_proposal,
    import_proposal,
    seed_proposal,
    spec_kit_artifacts,
)

# isort: split
from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Slot
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)


class WorkflowDialog(QDialog):
    def __init__(self, desktop, job_type):
        super().__init__(desktop)
        self.setWindowTitle("Autonomous development")
        self.resize(960, 720)
        self.desktop, self.job_type = desktop, job_type
        self.workflow = Workflow(desktop.local_state)
        self.active = self.approval = self.result = self.proposal = None
        self.inference = self.architect_review = None
        self.session = None
        self.objective_draft = self.catalog_review = None
        self.sealed_catalog = None
        self.context_baseline = None
        layout = QVBoxLayout(self)
        heading = QLabel("Development workbench")
        heading.setProperty("title", True)
        layout.addWidget(heading)
        self.stage_bar = QHBoxLayout()
        layout.addLayout(self.stage_bar)
        self.workflow_summary = QLabel("Select a project and apply an execution profile.")
        self.workflow_summary.setWordWrap(True)
        layout.addWidget(self.workflow_summary)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        self.status = QLabel("Select a clean repository and a verification catalog.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.cancel_button = QPushButton("Cancel active operation")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel)
        layout.addWidget(self.cancel_button)
        self.monitor_job = None
        self.monitor = QTimer(self)
        self.monitor.setInterval(1500)
        self.monitor.timeout.connect(self.refresh_run_state)
        self.monitor.start()

        self.planning = self.page("Plan")
        form = QFormLayout()
        self.planning.addLayout(form)
        self.source = QLineEdit()
        self.catalog = QLineEdit()
        self.planning_mode = QComboBox()
        self.planning_mode.addItems(["Reviewed milestone", "New objective"])
        form.addRow("Planning workflow", self.planning_mode)
        form.addRow("Source repository", self.path_field(self.source))
        self.buttons(form, ("Select registered project", self.select_project),
                     ("Register this project", self.register_project))
        catalog_row = form.rowCount()
        form.addRow("Verification catalog", self.path_field(self.catalog))
        self.spec = QComboBox(editable=True)
        self.spec.lineEdit().setPlaceholderText("Select a tracked milestone or leave blank for a new objective")
        milestone_row = form.rowCount()
        form.addRow("Tracked milestone", self.spec)
        plan_controls = self.buttons(self.planning, ("Find tracked milestones", self.find_milestones),
                                      ("Start from reviewed package", self.seed), ("Edit selected task", self.edit_task),
                                      ("Advanced plan inspection", self.advanced_plan))
        next_controls = self.buttons(self.planning, ("Continue to architecture", lambda: self.tabs.setCurrentIndex(1)),
                                      ("Continue to verification", lambda: self.tabs.setCurrentIndex(6)),
                                      ("Export Spec Kit artifacts", self.export_spec_kit))
        self.next_verification = next_controls.itemAt(1).widget()
        self.next_verification.setEnabled(False)

        def mode_visibility():
            reviewed = self.planning_mode.currentIndex() == 0
            form.setRowVisible(catalog_row, reviewed)
            form.setRowVisible(milestone_row, reviewed)
            for index in (0, 1):
                plan_controls.itemAt(index).widget().setVisible(reviewed)
            next_controls.itemAt(1).widget().setVisible(not reviewed)
            next_controls.itemAt(2).widget().setVisible(not reviewed)

        self.planning_mode.currentTextChanged.connect(mode_visibility)
        mode_visibility()
        self.tasks = QTreeWidget()
        self.tasks.setHeaderLabels(["Task", "Dependencies", "Writable files", "Verification"])
        self.tasks.setColumnWidth(2, 300)
        self.planning.addWidget(self.tasks)
        self.inspector = QPlainTextEdit("Select a task to inspect its objective, scope and acceptance criteria.", readOnly=True)
        self.inspector.setMaximumHeight(130)
        self.planning.addWidget(self.inspector)
        self.tasks.currentItemChanged.connect(self.inspect_task)

        self.architect = self.page("Architect")
        self.architect_paths = QLineEdit()
        self.architect_paths.setPlaceholderText("Optional additional tracked paths, separated by commas")
        self.architect.addWidget(self.architect_paths)
        self.architect_paths.hide()
        self.buttons(self.architect, ("Additional context paths (advanced)", self.toggle_context_paths))
        self.question = QPlainTextEdit()
        self.question.setPlaceholderText("Describe the objective or ask about the selected milestone.")
        self.architect.addWidget(self.question)
        self.buttons(self.architect, ("Suggest tracked context", self.suggest_context),
                     ("Index selected files (optional)", self.index_context))
        self.context = QTreeWidget()
        self.context.setHeaderLabels(["Include tracked file", "Symbols / imports", "Bytes"])
        self.context.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.context.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.context.setMaximumHeight(155)
        self.context.itemChanged.connect(self.invalidate)
        self.architect.addWidget(self.context)
        self.architect_content = QPlainTextEdit(readOnly=True)
        self.architect.addWidget(self.architect_content)
        self.buttons(self.architect, ("Load Spec Kit documents", self.open_spec_kit))
        architecture_controls = self.buttons(self.architect, ("Preview structured proposal", self.preview_architect),
                                             ("Preview requirements discussion", lambda: self.preview_architect(discussion=True)),
                                             ("Approve and send", self.generate_architect))
        self.send_button = architecture_controls.itemAt(2).widget()
        self.send_button.setEnabled(False)
        self.buttons(self.architect, ("Advanced request inspection", self.inspect_architect))

        self.execution = self.page("Execution")
        execution_controls = self.buttons(self.execution, ("Compile and preview", self.preview),
                                            ("Advanced execution inspection", self.advanced_execution),
                                            ("Approve and run", self.run))
        self.run_button = execution_controls.itemAt(2).widget()
        self.run_button.setEnabled(False)
        self.preview_text = QPlainTextEdit(readOnly=True)
        self.execution.addWidget(self.preview_text)
        self.run_state = QLabel("No active execution. Compile and review the exact package before approval.")
        self.run_state.setWordWrap(True)
        self.execution.addWidget(self.run_state)
        self.run_tasks = QTreeWidget()
        self.run_tasks.setHeaderLabels(["Task", "Runtime state", "Required gates"])
        self.run_tasks.setMaximumHeight(150)
        self.execution.addWidget(self.run_tasks)
        self.buttons(self.execution, ("Show / hide activity details", self.toggle_activity))
        self.events = QPlainTextEdit(readOnly=True)
        self.events.setMaximumBlockCount(2000)
        self.execution.addWidget(self.events)
        self.events.hide()

        self.results = self.page("Result")
        result_controls = self.buttons(self.results, ("Open session", self.open_session),
                                       ("Accept result", lambda: self.decide("accept")),
                                       ("Reject result", lambda: self.decide("reject")))
        self.accept_button = result_controls.itemAt(1).widget()
        self.reject_button = result_controls.itemAt(2).widget()
        self.accept_button.setEnabled(False)
        self.reject_button.setEnabled(False)
        recovery_controls = self.buttons(self.results, ("Reconcile ownership", lambda: self.recover("reconcile")),
                                         ("Retry / resume verified frontier", lambda: self.recover("retry")))
        self.reconcile_button = recovery_controls.itemAt(0).widget()
        self.retry_button = recovery_controls.itemAt(1).widget()
        self.reconcile_button.setEnabled(False)
        self.retry_button.setEnabled(False)
        self.report = QPlainTextEdit(readOnly=True)
        self.diff = QPlainTextEdit(readOnly=True)
        self.results.addWidget(self.report)
        self.results.addWidget(self.diff)
        self.profiles = OperatorProfiles(self)
        verification = self.page("Verification")
        self.verification_summary = QPlainTextEdit(readOnly=True)
        self.verification_summary.setPlaceholderText("Generate a separate verification proposal for the reviewed objective.")
        verification.addWidget(self.verification_summary)
        self.buttons(verification, ("Preview verification authoring", self.preview_verification),
                     ("Edit proposed fixture", self.edit_fixture),
                     ("Authorize baseline checks", self.check_baseline),
                     ("Approve catalog and seal", self.approve_catalog))
        self.stage_buttons = {}
        for index, name in ((0, "1  Objective and plan"), (1, "2  Architecture"), (6, "3  Verification"),
                            (2, "4  Execution"), (3, "5  Result"), (4, "Providers"), (5, "Profiles")):
            button = QPushButton(name)
            button.clicked.connect(lambda _, page=index: self.tabs.setCurrentIndex(page))
            self.stage_bar.addWidget(button)
            self.stage_buttons[index] = button
        self.tabs.tabBar().hide()
        self.tabs.currentChanged.connect(self.highlight_stage)
        self.highlight_stage(0)
        self.source.setText(desktop.repository.text())
        self.source.textChanged.connect(self.change_source)
        for field in (self.architect_paths, self.question):
            field.textChanged.connect(self.invalidate)
        self.catalog.textChanged.connect(self.clear_plan)
        self.spec.currentTextChanged.connect(self.clear_plan)
        self.planning_mode.currentTextChanged.connect(self.clear_plan)
        self.question.textChanged.connect(self.objective_changed)
        self.change_source()

    def highlight_stage(self, index):
        for page, button in self.stage_buttons.items():
            button.setProperty("primary", page == index)
            button.style().unpolish(button)
            button.style().polish(button)

    def toggle_context_paths(self):
        self.architect_paths.setVisible(not self.architect_paths.isVisible())

    def toggle_activity(self):
        self.events.setVisible(not self.events.isVisible())

    def refresh_run_state(self):
        project = Path(self.source.text()).name or "No project"
        if self.inference:
            ledger = self.inference.ledger.summary()
            remaining = ledger["budget"]["micros"] - sum(row["charged_micros"] for row in ledger["requests"])
            self.workflow_summary.setText(f"{project}  |  {self.inference.policy.mode}  |  "
                                          f"${remaining / 1e6:.4f} budget remaining  |  "
                                          f"{len(ledger['requests'])}/{ledger['budget']['requests']} requests  |  "
                                          f"{ledger['remaining_seconds']}s left")
        else:
            self.workflow_summary.setText(f"{project}  |  Apply an execution profile and budget before planning.")
        identifier = self.session
        if not identifier or self.active is None or self.monitor_job is not None:
            return
        job = self.job_type(lambda _: self.workflow.live_state(identifier),
                            lambda state: self.render_run_state(state) if self.session == identifier else None, None)
        self.monitor_job = job
        job.signals.done.connect(self.monitor_done)
        job.signals.failed.connect(self.monitor_failed)
        self.desktop.pool.start(job)

    @Slot(object, object)
    def monitor_done(self, job, state):
        if self.monitor_job is job:
            self.monitor_job = None
            if self.active:
                job.done(state)

    @Slot(object, str)
    def monitor_failed(self, job, message):
        if self.monitor_job is job:
            self.monitor_job = None
            if self.active:
                self.run_state.setText("Waiting for the next committed runtime observation.")

    def render_run_state(self, state):
        lines = [f"{state['outcome']}  |  {state['elapsed']}s  |  {state['harness']}"]
        if state["attempt"]:
            task, attempt, stage, model, classification = state["attempt"]
            lines.append(f"{task}  |  {model}  |  {stage}  |  {classification}  |  {attempt[:12]}")
        if state["frontier"]:
            lines.append(f"Verified dependency frontier: {state['frontier'][:12]}")
        if state["ledger"]:
            lines.extend(self.budget_lines(state["ledger"]))
        self.run_state.setText("\n".join(lines))
        self.run_tasks.clear()
        for task, title, status, gates in state["tasks"]:
            self.run_tasks.addTopLevelItem(QTreeWidgetItem([f"{task} {title}", status, gates]))

    def clear_plan(self, *_):
        self.invalidate()
        self.proposal = None
        self.objective_draft = self.catalog_review = None
        self.sealed_catalog = None
        self.tasks.clear()
        self.next_verification.setEnabled(False)

    def objective_changed(self):
        if self.planning_mode.currentIndex() == 1:
            self.clear_plan()
            self.context_baseline = None
            self.context.clear()

    def inspect_task(self, current, _previous):
        if current is None or self.proposal is None:
            self.inspector.setPlainText("Select a task to inspect its scope.")
            return
        task = self.proposal.tasks[self.tasks.indexOfTopLevelItem(current)]
        self.inspector.setPlainText(f"{task.objective}\nReads: {', '.join(task.reads) or 'None'}\n"
                                    f"Writes: {', '.join(task.writes)}\nAcceptance: " + "\n".join(task.acceptance))

    def suggest_context(self):
        source, objective = Path(self.source.text()), self.question.toPlainText()

        def display(found):
            self.context_baseline, rows, tests = found
            with QSignalBlocker(self.context):
                self.context.clear()
                for index, (_, path, symbols, length) in enumerate(rows):
                    item = QTreeWidgetItem([path, ", ".join(symbols), str(length)])
                    item.setCheckState(0, Qt.CheckState.Checked if index < 3 else Qt.CheckState.Unchecked)
                    self.context.addTopLevelItem(item)
            self.context.resizeColumnToContents(0)
            self.invalidate()
            self.status.setText(f"Context bound to {self.context_baseline[:12]}. Review selected files; "
                                f"{len(tests)} existing test files discovered statically.")

        self.job(lambda *_: self.workflow.suggest_context(source, objective), display)

    def selected_context(self):
        return tuple(self.context.topLevelItem(i).text(0) for i in range(self.context.topLevelItemCount())
                     if self.context.topLevelItem(i).checkState(0) == Qt.CheckState.Checked)

    def index_context(self):
        source, baseline = Path(self.source.text()), self.context_baseline
        paths, objective = self.selected_context(), self.question.toPlainText()
        if not baseline or not paths:
            self.status.setText("Suggest and select tracked context first.")
            return

        def display(approval):
            if self.confirm("Index only these selected files in the offline Docker boundary", fingerprint(approval)):
                self.job(lambda _, cancel: self.workflow.index_context(approval, fingerprint(approval), cancel),
                         self.show_index, cancellable=True)

        self.job(lambda *_: self.workflow.context_index_preview(source, baseline, paths, objective), display)

    def show_index(self, evidence):
        symbols = {}
        for qualified, kind, path, lines in evidence["rows"]:
            symbols.setdefault(path, []).append(f"{qualified.rsplit('.', 1)[-1]} ({kind}, {lines})")
        with QSignalBlocker(self.context):
            for index in range(self.context.topLevelItemCount()):
                item = self.context.topLevelItem(index)
                if item.text(0) in symbols:
                    item.setText(1, ", ".join(symbols[item.text(0)]) + " | Static: " + item.text(1).split(" | Static: ")[-1])
        metrics = evidence["metrics"]
        self.status.setText(f"Codebase Memory: {metrics['nodes']} nodes, {metrics['edges']} relationships; "
                            f"{len(evidence['rows'])} relevant symbols in {evidence['seconds']:.2f}s"
                            f"{' (cached)' if evidence.get('cached') else ''}. "
                            "Review the same selected files before context disclosure.")

    def change_source(self, *_):
        self.clear_plan()
        self.context_baseline = None
        self.context.clear()
        if self.inference and self.inference.source:
            self.invalidate_policy()
        self.spec.clear()
        self.spec.addItem("")
        if Path(self.source.text()).name.casefold() == "quidditch manager" and not self.catalog.text():
            reference = Path(__file__).resolve().parents[2] / "examples" / "af06" / "quidditch-m02"
            if reference.is_dir():
                self.catalog.setText(str(reference))

    def find_milestones(self):
        def find(*_):
            snapshot = source_snapshot(Path(source))
            return [name for name in sorted(snapshot.files) if name.lower().endswith(".md")
                    and {"milestones", "tasks", "specs"}.intersection(Path(name.lower()).parts[:-1])]

        def display(names):
            current = self.spec.currentText()
            self.spec.clear()
            self.spec.addItems(["", *names])
            self.spec.setCurrentText(current)
            self.status.setText(f"{len(names)} tracked milestones found.")

        source = self.source.text().strip()
        if source:
            self.job(find, display)

    def select_project(self):
        def display(entries):
            if not entries:
                self.status.setText("Browse to a repository and register it to see it here.")
                return
            selected, ok = QInputDialog.getItem(self, "Registered projects", "Repository",
                                                [row["repo"] for row in entries], editable=False)
            if ok:
                self.source.setText(selected)

        self.job(lambda *_: self.desktop.library.entries(), display)

    def register_project(self):
        source = self.source.text().strip()
        if not source:
            return

        def register(*_):
            rows = self.desktop.library.entries()
            if any(row["repo"] == str(Path(source).resolve()) for row in rows):
                return rows
            return self.desktop.library.remember(Path(source), None)

        def display(rows):
            self.desktop._projects_list(rows)
            self.desktop.save_selection("project", str(Path(source).resolve()))
            self.status.setText("Project registered.")

        self.job(register, display)

    def page(self, name):
        widget = QWidget()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(widget)
        self.tabs.addTab(scroll, name)
        return QVBoxLayout(widget)

    @staticmethod
    def buttons(layout, *actions):
        row = QHBoxLayout()
        for title, action in actions:
            button = QPushButton(title)
            if title in ("Approve and send", "Approve and run", "Approve catalog and seal", "Accept result",
                         "Apply profiles and start budget", "Start from reviewed package"):
                button.setProperty("primary", True)
            button.clicked.connect(action)
            row.addWidget(button)
        if isinstance(layout, QFormLayout):
            layout.addRow(row)
        else:
            layout.addLayout(row)
        return row

    def path_field(self, field):
        row = QHBoxLayout()
        row.addWidget(field)
        button = QPushButton("Browse…")
        button.clicked.connect(lambda: self.browse(field))
        row.addWidget(button)
        return row

    def browse(self, field):
        path = QFileDialog.getExistingDirectory(self, "Select a directory", field.text())
        if path:
            field.setText(path)

    def invalidate(self, *_):
        self.approval = self.architect_review = None
        self.preview_text.clear()
        self.send_button.setEnabled(False)
        self.run_button.setEnabled(False)

    def invalidate_policy(self, *_):
        self.inference = None
        self.invalidate()
        if hasattr(self, "profiles"):
            self.profiles.state.setText("Apply the edited profile before previewing a workflow.")

    def apply_policy(self):
        if self.inference is not None:
            self.status.setText("The displayed policy already has a workflow budget.")
            return
        try:
            self.configuration = self.profiles.configuration()
            policy = self.configuration[0]
            self.inference = InferenceSession(policy, self.profiles.key.text() or None)
        except (ValueError, TypeError) as error:
            self.status.setText(redact(str(error))[:480])
            return
        self.profiles.key.clear()
        self.invalidate()
        self.profiles.state.setText(f"{policy.mode} budget started. Approve the exact context before generation.")

    def job(self, operation, done, *, cancellable=False):
        if self.active:
            return
        cancel = Event()
        job = self.job_type(lambda emit: operation(emit, cancel), done, None)
        self.active = (job, cancel)
        self.tabs.setEnabled(False)
        for button in self.stage_buttons.values():
            button.setEnabled(False)
        self.cancel_button.setEnabled(cancellable)
        job.signals.event.connect(self.log)
        job.signals.done.connect(self.completed)
        job.signals.failed.connect(self.failed)
        self.status.setText("Working…")
        self.desktop.pool.start(job)

    @Slot(object)
    def log(self, event):
        self.events.appendPlainText(redact(str(event))[:1024])

    def settled(self, job):
        if not self.active or self.active[0] is not job:
            return False
        self.active = None
        self.tabs.setEnabled(True)
        for button in self.stage_buttons.values():
            button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        return True

    @Slot(object, object)
    def completed(self, job, value):
        if self.settled(job):
            self.status.setText("Ready")
            job.done(value)

    @Slot(object, str)
    def failed(self, job, message):
        if self.settled(job):
            self.status.setText(message)

    def cancel(self):
        if self.active:
            self.active[1].set()
            self.status.setText("Cancellation requested. Waiting for cleanup.")

    def reject(self):
        if not self.active:
            self.profiles.key.clear()
            self.inference = None
            self.invalidate()
            super().reject()

    def closeEvent(self, event):
        if self.active:
            event.ignore()
        else:
            super().closeEvent(event)

    def seed(self):
        source, catalog, spec = Path(self.source.text()), Path(self.catalog.text()), self.spec.currentText().strip()
        self.job(lambda *_: self.with_gate_inventory(seed_proposal(source, catalog, spec or None), catalog),
                 self.show_proposal)

    def open_proposal(self):
        filename, _ = QFileDialog.getOpenFileName(self, "Open planning artifact", filter="JSON (*.json)")
        if filename:
            catalog = Path(self.catalog.text())
            self.job(lambda *_: self.with_gate_inventory(import_proposal(_read(Path(filename), 128 * 1024).decode()),
                                                         catalog), self.show_proposal)

    @staticmethod
    def with_gate_inventory(proposal, catalog):
        inventory = GateInventory.model_validate_json(scan(catalog)["gates.json"])
        return proposal, inventory

    def show_proposal(self, reviewed):
        self.invalidate()
        self.proposal, self.gate_inventory = reviewed
        self.tasks.clear()
        for task in self.proposal.tasks:
            check = self.gate_inventory.tasks.get(task.id) if self.gate_inventory else None
            item = QTreeWidgetItem([f"{task.id}  {task.title}", ", ".join(task.depends_on) or "None",
                                    ", ".join(task.writes),
                                    ", ".join(gate.id for gate in check.gates) if check else "Awaiting verification review"])
            item.setToolTip(0, task.objective)
            item.setToolTip(2, "\n".join(task.writes))
            self.tasks.addTopLevelItem(item)
        self.tasks.resizeColumnToContents(0)
        self.tabs.setCurrentIndex(0)

    def advanced_plan(self):
        action, ok = QInputDialog.getItem(self, "Advanced planning", "Action",
                                          ["Inspect current proposal", "Import proposal JSON", "Copy proposal schema"],
                                          editable=False)
        if ok and action == "Import proposal JSON":
            self.open_proposal()
        elif ok and action == "Copy proposal schema":
            QApplication.clipboard().setText(json.dumps(Proposal.model_json_schema(), indent=2))
        elif ok and self.proposal:
            self.show_text("Internal proposal", self.proposal.model_dump_json(indent=2))

    def edit_task(self):
        index = self.tasks.indexOfTopLevelItem(self.tasks.currentItem())
        if self.proposal is None or index < 0:
            return
        task = self.proposal.tasks[index]
        editor = QDialog(self)
        editor.setWindowTitle(f"Edit {task.id}")
        form = QFormLayout(editor)
        title, objective = QLineEdit(task.title), QLineEdit(task.objective)
        acceptance = QPlainTextEdit("\n".join(task.acceptance))
        instructions = QPlainTextEdit(task.instructions)
        for name, field in (("Title", title), ("Objective", objective),
                            ("Acceptance criteria (one per line)", acceptance), ("Instructions", instructions)):
            form.addRow(name, field)
        if self.objective_draft:
            reads = QPlainTextEdit("\n".join(task.reads))
            writes = QPlainTextEdit("\n".join(task.writes))
            form.addRow("Proposed read files (one per line)", reads)
            form.addRow("Proposed write files (one per line)", writes)
        self.buttons(form, ("Save task", editor.accept), ("Cancel", editor.reject))
        if editor.exec():
            data = task.model_dump()
            data.update(title=title.text(), objective=objective.text(), instructions=instructions.toPlainText(),
                        acceptance=tuple(line.strip() for line in acceptance.toPlainText().splitlines() if line.strip()))
            if self.objective_draft:
                data.update(reads=tuple(line.strip() for line in reads.toPlainText().splitlines() if line.strip()),
                            writes=tuple(line.strip() for line in writes.toPlainText().splitlines() if line.strip()))
            try:
                revised = type(task).model_validate(data)
                tasks = self.proposal.tasks[:index] + (revised,) + self.proposal.tasks[index + 1:]
                proposal = self.proposal.model_copy(update={"tasks": tasks})
                if self.objective_draft:
                    self.objective_draft = self.objective_draft.model_copy(update={"proposal": proposal})
                    self.catalog_review = None
                    self.sealed_catalog = None
                self.show_proposal((proposal, self.gate_inventory))
            except ValueError as error:
                self.status.setText(redact(str(error))[:480])

    def export_spec_kit(self):
        if self.objective_draft is None:
            self.status.setText("Generate a new objective draft before exporting Spec Kit artifacts.")
            return
        draft = self.objective_draft
        self.job(lambda *_: self.workflow.export_spec_kit(draft),
                 lambda folder: self.status.setText(f"Spec Kit feature documents saved in {folder}"))

    def open_spec_kit(self):
        folder = QFileDialog.getExistingDirectory(self, "Select a Spec Kit feature directory")
        if folder:
            self.job(lambda *_: spec_kit_artifacts(Path(folder)), self.question.setPlainText)

    def ask(self, title, message):
        return QMessageBox.question(self, title, message, QMessageBox.StandardButton.Yes |
                                    QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Yes

    def ask_text(self, title, label):
        return QInputDialog.getText(self, title, label)

    def confirm(self, title, digest):
        box = QMessageBox(QMessageBox.Icon.Question, title, "Approve the exact preview you just reviewed?",
                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel, self)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        box.setDetailedText(f"Approval digest\n{digest}")
        return box.exec() == QMessageBox.StandardButton.Yes

    def show_text(self, title, content):
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(780, 560)
        QVBoxLayout(dialog).addWidget(QPlainTextEdit(content, readOnly=True))
        dialog.exec()

    def preview_architect(self, *, discussion=False):
        inference = self.inference
        if inference is None:
            self.status.setText("Apply a profile and shared budget first.")
            return
        source, catalog = Path(self.source.text()), Path(self.catalog.text())
        spec = self.spec.currentText().strip() or None
        model, objective = self.configuration[2], self.question.toPlainText()
        if self.planning_mode.currentIndex() == 1:
            self.preview_objective("clarification" if discussion else "objective")
            return
        paths = self.selected_context() or tuple(name.strip() for name in self.architect_paths.text().split(",") if name.strip())
        if not discussion and not objective.strip() and spec:
            objective = "Develop an independently verifiable implementation plan for the selected milestone."
        purpose = "discussion" if discussion else "proposal"
        self.job(lambda *_: self.workflow.architect_preview(source, catalog, spec, paths, objective, model, inference,
                                                            purpose=purpose),
                 self.show_architect_preview)

    def preview_objective(self, purpose):
        if not self.inference or not self.context_baseline:
            self.status.setText("Apply a profile, describe the objective and suggest tracked context first.")
            return
        inference, baseline = self.inference, self.context_baseline
        source, paths = Path(self.source.text()), self.selected_context()
        model, objective = self.configuration[2], self.question.toPlainText()
        draft = self.objective_draft if purpose == "verification" else None
        self.job(lambda *_: self.workflow.objective_preview(source, baseline, paths, objective, model, inference,
                                                            purpose=purpose, draft=draft),
                 self.show_architect_preview)

    def preview_verification(self):
        if self.objective_draft is None:
            self.status.setText("Generate and review a new objective plan first.")
            return
        self.tabs.setCurrentIndex(1)
        self.preview_objective("verification")

    def show_architect_preview(self, review):
        self.architect_review = review
        self.send_button.setEnabled(True)
        paid = self.inference.policy.model("architect")
        destination = f"{self.inference.policy.endpoint} / {paid.model}" if paid else review.identity.model
        extra = ", ".join(self.selected_context()) or self.architect_paths.text().strip()
        self.architect_content.setPlainText(
            f"Review {review.purpose} request to {destination}\n"
            f"Repository {review.source}\nBaseline {review.baseline}\n"
            f"Tracked milestone {review.spec or 'None selected'}\n"
            f"Additional tracked context {extra or 'None'}\n"
            f"{len(review.prompt.encode())} bytes include the objective and reviewed catalog.\n\n"
            "Use Advanced request inspection to read the exact outbound text and approval details."
        )

    def inspect_architect(self):
        review = self.architect_review
        if review:
            self.show_text("Exact architecture request", f"Approval digest {fingerprint(review)}\n\n{review.prompt}")

    def generate_architect(self):
        review, inference = self.architect_review, self.inference
        if review is None or inference is None:
            return
        digest, catalog = fingerprint(review), Path(self.catalog.text())
        title = "Approve external repository context transfer" if inference.policy.model("architect") else (
            "Approve local architecture request"
        )
        if self.confirm(title, digest) and self.architect_review is review and self.inference is inference:
            self.architect_review = None
            self.send_button.setEnabled(False)
            if review.purpose == "objective":
                self.job(lambda _, cancel: self.workflow.draft_objective(review, digest, inference, cancel),
                         self.show_objective, cancellable=True)
                return
            if review.purpose == "verification":
                draft = self.objective_draft
                self.job(lambda _, cancel: self.workflow.draft_verification(review, digest, draft, inference, cancel),
                         self.show_catalog, cancellable=True)
                return
            if review.purpose in ("discussion", "clarification"):
                operation, display = self.workflow.discuss, self.architect_content.setPlainText
                if review.purpose == "clarification":
                    catalog = None
            else:
                def operation(*args):
                    return self.with_gate_inventory(self.workflow.generate_proposal(*args), catalog)
                display = self.show_proposal
            self.job(lambda _, cancel: operation(review, digest, catalog, inference, cancel), display, cancellable=True)

    def show_objective(self, draft):
        self.objective_draft = draft
        self.catalog_review = None
        self.sealed_catalog = None
        self.show_proposal((draft.proposal, None))
        self.next_verification.setEnabled(True)
        self.status.setText("Review the proposed task scopes and acceptance criteria, then author verification.")

    def show_catalog(self, review):
        self.invalidate()
        self.catalog_review = review
        self.sealed_catalog = None
        lines = [review.draft.proposal.name, "Review each gate and all proposed fixture code before sealing."]
        for task, gates in zip(review.draft.proposal.tasks, review.verification.task_gates, strict=True):
            lines.extend(["", f"{task.id}  {task.title}", f"Writes: {', '.join(task.writes)}"])
            lines.extend(self.describe_gate(gate) for gate in gates)
        lines.append("\nCumulative gates")
        lines.extend(self.describe_gate(gate) for gate in review.verification.final)
        for fixture in review.verification.fixtures:
            lines.extend(["", fixture.path, fixture.contents])
        self.verification_summary.setPlainText("\n".join(lines))
        self.tabs.setCurrentIndex(self.tabs.count() - 1)

    def edit_fixture(self):
        review = self.catalog_review
        if review is None or not review.verification.fixtures:
            self.status.setText("Generate a verification draft with fixtures first.")
            return
        choices = [item.path for item in review.verification.fixtures]
        selected, ok = QInputDialog.getItem(self, "Review verification code", "Fixture", choices, editable=False)
        if not ok:
            return
        index = choices.index(selected)
        item = review.verification.fixtures[index]
        editor = QDialog(self)
        editor.setWindowTitle("Edit unapproved verification fixture")
        editor.resize(820, 560)
        layout = QVBoxLayout(editor)
        contents = QPlainTextEdit(item.contents)
        layout.addWidget(contents)
        self.buttons(layout, ("Review changes", editor.accept), ("Cancel", editor.reject))
        if editor.exec():
            try:
                revised = type(item)(path=item.path, contents=contents.toPlainText())
                fixtures = list(review.verification.fixtures)
                fixtures[index] = revised
                verification = review.verification.model_copy(update={"fixtures": tuple(fixtures)})
                self.job(lambda *_: self.workflow.review_catalog(review.draft, verification), self.show_catalog)
            except ValueError as error:
                self.status.setText(redact(str(error))[:480])

    @staticmethod
    def describe_gate(gate):
        if gate.kind == "file":
            return f"{gate.id}: exact bytes in {gate.path}\nExpected text:\n{gate.text}"
        return (f"{gate.id}: {gate.kind}\nInputs: {', '.join(gate.inputs)}\nTargets: {', '.join(gate.targets)}"
                + ("\nRequired tests: " + ", ".join(gate.required_tests) if gate.required_tests else ""))

    def approve_catalog(self):
        review = self.catalog_review
        if review is None:
            self.status.setText("Generate a verification proposal before approving a catalog.")
            return
        digest = fingerprint(review)
        if self.confirm("Approve exact tasks, scopes, fixtures and verification catalog", digest) and review is self.catalog_review:
            def display(directory):
                self.sealed_catalog = directory
                with QSignalBlocker(self.catalog):
                    self.catalog.setText(str(directory))
                self.show_proposal(self.with_gate_inventory(review.draft.proposal, directory))
                self.status.setText("Catalog sealed. Review execution preview and authorize separately.")

            self.job(lambda *_: self.workflow.seal_catalog(review, digest), display)

    def check_baseline(self):
        review = self.catalog_review
        if review is None:
            self.status.setText("Generate and inspect the proposed verification code first.")
            return

        def display(approval):
            if self.catalog_review is review and self.confirm(
                    "Authorize reviewed fixtures in the offline baseline verifier", fingerprint(approval)):
                self.job(lambda _, cancel: self.workflow.baseline_checks(
                    review, approval, fingerprint(approval), cancel),
                    lambda results: self.verification_summary.appendPlainText(
                        "\nOriginal baseline observations (not acceptance)\n" + "\n".join(results)),
                    cancellable=True)

        self.job(lambda *_: self.workflow.baseline_preview(review), display)

    def preview(self):
        source_text, catalog_text = self.source.text().strip(), self.catalog.text().strip()
        proposal, inference = self.proposal, self.inference
        if proposal is None or inference is None:
            self.status.setText("Prepare a plan and apply an execution profile first.")
            return
        if self.planning_mode.currentIndex() == 1 and (self.catalog_review is None or self.sealed_catalog is None):
            self.status.setText("Approve and seal the verification catalog before preparing execution.")
            return
        policy, models, _, attempts, executor, attempt_time = self.configuration
        expected_package = self.catalog_review.package if self.planning_mode.currentIndex() == 1 else None

        def prepare(*_):
            if not source_text or not catalog_text:
                raise GateError("Select the source repository and verification catalog")
            source, catalog = Path(source_text), Path(catalog_text)
            package = compile_proposal(source, proposal, catalog)
            if expected_package is not None and package.digest != expected_package:
                raise GateError("The sealed catalog differs from the exact approved draft.")
            preview = self.workflow.preview(source, package, executor=executor,
                                            native_image=NATIVE_IMAGE if executor == "native" else None,
                                            attempts=attempts, seconds=policy.budget.seconds,
                                            attempt_seconds=attempt_time, inference=inference, local_models=models)
            return preview, package
        self.approval = None
        self.job(prepare, self.show_preview)

    def show_preview(self, value):
        preview, package = value
        self.approval = value
        self.run_button.setEnabled(True)
        data = {"source": preview.source, "baseline": preview.baseline, "tree": preview.source_tree,
                "package": package.digest, "approval": fingerprint(preview), "harness": preview.executor,
                "image": preview.coding_image, "expires": preview.expires.isoformat(),
                "seconds": preview.max_seconds, "attempt_seconds": preview.attempt_seconds,
                "workers": [model.model_dump(mode="json") for model in preview.workers],
                "verifier": preview.settings.verifier.model_dump(mode="json") if preview.settings.verifier else None,
                "scopes": [row.model_dump(mode="json") for row in preview.source_limits],
                "plan": json.loads(package.files["plan.json"]), "gates": json.loads(package.files["gates.json"]),
                "files": package.manifest.files}
        if preview.inference_policy:
            data["inference_policy"] = preview.inference_policy.model_dump(mode="json")
            data["remaining_workflow_budget"] = self.inference.ledger.summary()
            if any(worker.cloud_role for worker in preview.workers):
                data["external_transfer"] = (
                    "The external endpoint receives task instructions, approved file projections, tool calls and results, "
                    "generated edits and relevant verification diagnostics on paid attempts. Review the scopes below."
                )
        self.preview_data = data
        self.run_state.setText("Execution preview ready. No worker has been launched.")
        self.run_tasks.clear()
        for task in self.proposal.tasks:
            names = ", ".join(gate["id"] for gate in data["gates"]["tasks"][task.id]["gates"])
            self.run_tasks.addTopLevelItem(QTreeWidgetItem([f"{task.id} {task.title}", "PLANNED", names]))
        lines = [f"Repository  {preview.source}", f"Baseline  {preview.baseline}",
                 f"Coding harness  {preview.executor}", f"Attempt timeout  {preview.attempt_seconds}s"]
        for worker in preview.workers:
            paid = preview.inference_policy.model(worker.cloud_role) if worker.cloud_role else None
            model = paid.model if paid else worker.identity.model
            lines.append(f"{worker.cloud_role or 'Local worker'}  {model} ({worker.attempts} attempts)")
            if paid:
                reserve = (paid.input_ceiling * paid.input_micros_per_million +
                           paid.output_ceiling * paid.output_micros_per_million + 999_999) // 1_000_000
                lines.append(f"  Maximum reservation per request  ${reserve / 1e6:.6f}")
        if "external_transfer" in data:
            lines.extend(["", f"External transfer to {preview.inference_policy.endpoint}", data["external_transfer"]])
        lines.extend(["", *self.budget_lines(data["remaining_workflow_budget"]), "", "Verification and writable scope"])
        for index, task in enumerate(self.proposal.tasks):
            gates = data["gates"]["tasks"][task.id]["gates"]
            names = ", ".join(gate["id"] for gate in gates)
            self.tasks.topLevelItem(index).setText(3, names)
            lines.extend([f"{task.id}  {task.title}", f"  Write  {', '.join(task.writes)}",
                          f"  Read  {', '.join(task.reads) or 'No extra paths'}", f"  Verify  {names}"])
        lines.append("Final verification  " + ", ".join(gate["id"] for gate in data["gates"]["final"]))
        self.preview_text.setPlainText("\n".join(lines))

    @staticmethod
    def budget_lines(ledger):
        rows, budget = ledger["requests"], ledger["budget"]
        charged = sum(row["charged_micros"] for row in rows)
        estimated = sum(row["estimated_micros"] or 0 for row in rows)
        tokens = sum(row["charged_tokens"] for row in rows)
        reported = sum((row["input_tokens"] or 0) + (row["output_tokens"] or 0) for row in rows)
        unknown = sum(row["estimated_micros"] is None for row in rows)
        return [f"Estimated usage from reported requests  ${estimated / 1e6:.6f}",
                f"Budget remaining  ${(budget['micros'] - charged) / 1e6:.6f} of ${budget['micros'] / 1e6:.6f}",
                f"{len(rows)} of {budget['requests']} requests used  |  {reported} reported tokens",
                f"{budget['tokens'] - tokens} tokens reserved capacity remaining  |  {ledger['remaining_seconds']}s left",
                f"Usage or charge uncertain for {unknown} requests. Provider bill unavailable."]

    def advanced_execution(self):
        if not self.approval:
            return
        action, ok = QInputDialog.getItem(self, "Advanced execution", "Action",
                                          ["Inspect exact approval metadata", "Inspect sealed package member"], editable=False)
        if ok and action == "Inspect exact approval metadata":
            self.show_text(action, json.dumps(self.preview_data, indent=2))
        elif ok:
            self.inspect_member()

    def inspect_member(self):
        if self.approval:
            package = self.approval[1]
            name, ok = QInputDialog.getItem(self, "Inspect exact sealed bytes", "File", sorted(package.files),
                                            editable=False)
            if ok:
                dialog = QDialog(self)
                dialog.setWindowTitle(name)
                dialog.resize(780, 560)
                QVBoxLayout(dialog).addWidget(QPlainTextEdit(package.files[name].decode("utf-8"), readOnly=True))
                dialog.exec()

    def run(self):
        if not self.approval:
            return
        approved = self.approval
        inference = self.inference
        preview, package = approved
        digest = fingerprint(preview)
        title = ("Approve budgeted execution and external repository context transfer"
                 if any(worker.cloud_role for worker in preview.workers) else "Approve autonomous local execution")
        if self.confirm(title, digest) and self.approval is approved and self.inference is inference:
            self.approval = None
            self.run_button.setEnabled(False)
            self.session = preview.id
            self.result = None
            self.accept_button.setEnabled(False)
            self.reject_button.setEnabled(False)
            self.events.clear()
            self.run_tasks.clear()
            self.tabs.setCurrentIndex(2)
            self.run_state.setText("Authorized. Preparing session and verifying the selected environment.")
            self.job(lambda emit, cancel: self.workflow.run(preview, package, digest, cancel, emit, inference,
                                                            graphical=True),
                     self.show_result, cancellable=True)

    def open_session(self):
        def display(recent):
            if not recent:
                self.status.setText("There are no recorded sessions to open.")
                return
            identifier, ok = QInputDialog.getItem(self, "Open local workflow session", "Recent sessions",
                                                  recent, editable=False)
            if ok:
                self.session, self.result = identifier, None
                self.accept_button.setEnabled(False)
                self.reject_button.setEnabled(False)
                self.job(lambda *_: self.workflow.inspect(identifier, graphical=True), self.show_result)

        self.job(lambda *_: self.workflow.sessions(), display)

    def show_result(self, value):
        progress, result, (report, ledger), patch, verdict, operator = value
        self.result = (result, operator) if result and not verdict else None
        self.accept_button.setEnabled(self.result is not None and progress.outcome == "SUCCESS")
        self.reject_button.setEnabled(self.result is not None)
        self.reconcile_button.setEnabled(progress.outcome == "INTERRUPTED")
        self.retry_button.setEnabled(progress.outcome in ("BLOCKED", "INTERRUPTED"))
        if progress.outcome in ("BLOCKED", "INTERRUPTED"):
            report += ("\n\nReview the attempt, transport and cleanup details above. "
                       "Use Reconcile ownership only after prior execution has stopped. "
                       "Retry requires verified cleanup, a current authorization and remaining budget. "
                       "An expired or unavailable cloud budget requires a fresh approved session.")
            if "provider_event_limit" in report:
                report += ("\nThe coding helper stopped after its provider diagnostic limit. "
                           "Select the repaired, independently verified coding image in Desktop Settings "
                           "before preparing a new session.")
        decision = f"\nOperator decision: {verdict.decision}\n" if verdict else ""
        if ledger:
            summary = "\n".join(self.budget_lines(ledger.model_dump(mode="json")))
            report = f"{summary}\n\n{report}"
        self.report.setPlainText(f"{progress.outcome}\n{decision}\n{report}")
        self.diff.setPlainText(patch)
        self.tabs.setCurrentIndex(3)

    def recover(self, action):
        identifier, inference = self.session, self.inference
        if not identifier:
            return

        def display(approval):
            title = ("Authorize ownership reconciliation (no inference)" if action == "reconcile"
                     else "Authorize retry from the verified frontier (may incur charges)")
            if self.confirm(title, fingerprint(approval)) and self.session == identifier and self.inference is inference:
                self.job(lambda emit, cancel: self.workflow.recover(
                    approval, fingerprint(approval), cancel, emit, inference), self.show_result,
                    cancellable=action == "retry")

        self.job(lambda *_: self.workflow.recovery_preview(identifier, action, inference), display)

    def decide(self, action):
        if not self.result:
            return
        previous = self.result
        result, operator = previous
        decision = Disposition(session=self.session, decision=action, reviewer=operator, result=result)
        digest = fingerprint(decision)
        if self.confirm(f"{action.capitalize()} result {result.commit}", digest) and self.result is previous:
            def save(*_):
                self.workflow.decide(decision, digest)
                return self.workflow.inspect(decision.session, graphical=True)
            self.job(save, self.show_result)
