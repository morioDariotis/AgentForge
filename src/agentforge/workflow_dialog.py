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
from PySide6.QtCore import Slot
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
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
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        self.status = QLabel("Select a clean repository and a verification catalog.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.cancel_button = QPushButton("Cancel active operation")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel)
        layout.addWidget(self.cancel_button)

        self.planning = self.page("Plan")
        form = QFormLayout()
        self.planning.addLayout(form)
        self.source = QLineEdit()
        self.catalog = QLineEdit()
        form.addRow("Source repository", self.path_field(self.source))
        self.buttons(form, ("Select registered project", self.select_project),
                     ("Register this project", self.register_project))
        form.addRow("Verification catalog", self.path_field(self.catalog))
        self.spec = QComboBox(editable=True)
        self.spec.lineEdit().setPlaceholderText("Select a tracked milestone or leave blank for a new objective")
        form.addRow("Tracked milestone", self.spec)
        self.buttons(self.planning, ("Find tracked milestones", self.find_milestones),
                     ("Start from reviewed package", self.seed), ("Edit selected task", self.edit_task),
                     ("Advanced plan inspection", self.advanced_plan))
        self.tasks = QTreeWidget()
        self.tasks.setHeaderLabels(["Task", "Dependencies", "Writable files", "Verification"])
        self.tasks.setColumnWidth(2, 300)
        self.planning.addWidget(self.tasks)

        self.architect = self.page("Architect")
        self.architect_paths = QLineEdit()
        self.architect_paths.setPlaceholderText("Optional additional tracked paths, separated by commas")
        self.architect.addWidget(self.architect_paths)
        self.question = QPlainTextEdit()
        self.question.setPlaceholderText("Describe the objective or ask about the selected milestone.")
        self.architect.addWidget(self.question)
        self.architect_content = QPlainTextEdit(readOnly=True)
        self.architect.addWidget(self.architect_content)
        self.buttons(self.architect, ("Load Spec Kit documents", self.open_spec_kit))
        self.buttons(self.architect, ("Preview structured proposal", self.preview_architect),
                     ("Preview requirements discussion", lambda: self.preview_architect(discussion=True)),
                     ("Approve and send", self.generate_architect))
        self.buttons(self.architect, ("Advanced request inspection", self.inspect_architect))

        self.execution = self.page("Execution")
        self.buttons(self.execution, ("Compile and preview", self.preview), ("Advanced execution inspection", self.advanced_execution),
                     ("Approve and run", self.run))
        self.preview_text = QPlainTextEdit(readOnly=True)
        self.execution.addWidget(self.preview_text)
        self.events = QPlainTextEdit(readOnly=True)
        self.events.setMaximumBlockCount(2000)
        self.execution.addWidget(self.events)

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
        self.source.setText(desktop.repository.text())
        self.source.textChanged.connect(self.change_source)
        for field in (self.architect_paths, self.question):
            field.textChanged.connect(self.invalidate)
        self.catalog.textChanged.connect(self.clear_plan)
        self.spec.currentTextChanged.connect(self.clear_plan)
        self.change_source()

    def clear_plan(self, *_):
        self.invalidate()
        self.proposal = None
        self.tasks.clear()

    def change_source(self, *_):
        self.clear_plan()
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
            if any(row["repo"] == str(Path(source).resolve()) for row in self.desktop.library.entries()):
                return
            self.desktop.library.remember(Path(source), None)

        self.job(register, lambda _: self.status.setText("Project registered."))

    def page(self, name):
        widget = QWidget()
        self.tabs.addTab(widget, name)
        return QVBoxLayout(widget)

    @staticmethod
    def buttons(layout, *actions):
        row = QHBoxLayout()
        for title, action in actions:
            button = QPushButton(title)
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
            check = self.gate_inventory.tasks.get(task.id)
            item = QTreeWidgetItem([f"{task.id}  {task.title}", ", ".join(task.depends_on) or "None",
                                    ", ".join(task.writes),
                                    ", ".join(gate.id for gate in check.gates) if check else "Missing from catalog"])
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
        self.buttons(form, ("Save task", editor.accept), ("Cancel", editor.reject))
        if editor.exec():
            data = task.model_dump()
            data.update(title=title.text(), objective=objective.text(), instructions=instructions.toPlainText(),
                        acceptance=tuple(line.strip() for line in acceptance.toPlainText().splitlines() if line.strip()))
            try:
                revised = type(task).model_validate(data)
                tasks = self.proposal.tasks[:index] + (revised,) + self.proposal.tasks[index + 1:]
                self.show_proposal((self.proposal.model_copy(update={"tasks": tasks}), self.gate_inventory))
            except ValueError as error:
                self.status.setText(redact(str(error))[:480])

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
        paths = tuple(name.strip() for name in self.architect_paths.text().split(",") if name.strip())
        if not discussion and not objective.strip() and spec:
            objective = "Develop an independently verifiable implementation plan for the selected milestone."
        purpose = "discussion" if discussion else "proposal"
        self.job(lambda *_: self.workflow.architect_preview(source, catalog, spec, paths, objective, model, inference,
                                                            purpose=purpose),
                 self.show_architect_preview)

    def show_architect_preview(self, review):
        self.architect_review = review
        paid = self.inference.policy.model("architect")
        destination = f"{self.inference.policy.endpoint} / {paid.model}" if paid else review.identity.model
        extra = self.architect_paths.text().strip()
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
            if review.purpose == "discussion":
                operation, display = self.workflow.discuss, self.architect_content.setPlainText
            else:
                def operation(*args):
                    return self.with_gate_inventory(self.workflow.generate_proposal(*args), catalog)
                display = self.show_proposal
            self.job(lambda _, cancel: operation(review, digest, catalog, inference, cancel), display, cancellable=True)

    def preview(self):
        source_text, catalog_text = self.source.text().strip(), self.catalog.text().strip()
        proposal, inference = self.proposal, self.inference
        if proposal is None or inference is None:
            self.status.setText("Prepare a plan and apply an execution profile first.")
            return
        policy, models, _, attempts, executor, attempt_time = self.configuration

        def prepare(*_):
            if not source_text or not catalog_text:
                raise GateError("Select the source repository and verification catalog")
            source, catalog = Path(source_text), Path(catalog_text)
            package = compile_proposal(source, proposal, catalog)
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
            self.session = preview.id
            self.result = None
            self.accept_button.setEnabled(False)
            self.reject_button.setEnabled(False)
            self.events.clear()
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
