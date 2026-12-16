"""Autonomous sessions in the existing AgentForge desktop."""

import json
from pathlib import Path
from threading import Event

from .gate_engine import redact
from .gate_spec import GateError, fingerprint
from .inference import InferencePolicy, InferenceSession
from .workflow import (
    Disposition,
    Proposal,
    Workflow,
    _read,
    compile_proposal,
    import_proposal,
    milestone_text,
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
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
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
        self.active = self.approval = self.result = self.chat = None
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
        form.addRow("Verification catalog", self.path_field(self.catalog))
        self.spec = QLineEdit()
        self.spec.setPlaceholderText("tasks/M02.md")
        form.addRow("Tracked milestone specification", self.spec)
        self.buttons(self.planning, ("Start from reviewed package", self.seed), ("Open proposal JSON", self.open_proposal),
                     ("Copy proposal schema", self.copy_schema))
        self.proposal = QPlainTextEdit()
        self.proposal.setPlaceholderText("Paste structured architect output or edit the imported plan.")
        self.planning.addWidget(self.proposal)

        self.architect = self.page("Architect")
        self.architect_model = QLineEdit()
        self.architect_model.setPlaceholderText("Name of a local Ollama model")
        self.architect.addWidget(self.architect_model)
        self.architect_paths = QLineEdit()
        self.architect_paths.setPlaceholderText("Additional tracked paths, separated by commas")
        self.architect.addWidget(self.architect_paths)
        self.question = QPlainTextEdit()
        self.question.setPlaceholderText("Describe the objective or ask about the selected milestone.")
        self.architect.addWidget(self.question)
        self.architect_content = QPlainTextEdit(readOnly=True)
        self.architect.addWidget(self.architect_content)
        self.buttons(self.architect, ("Load Spec Kit documents", self.open_spec_kit))
        self.buttons(self.architect, ("Preview local discussion", self.plan_chat), ("Send approved text", self.send_chat),
                     ("Use response as proposal", self.adopt))
        self.buttons(self.architect, ("Preview structured proposal", self.preview_architect),
                     ("Approve and generate", self.generate_architect))
        self.answer = ""

        self.execution = self.page("Execution")
        form = QFormLayout()
        self.execution.addLayout(form)
        self.executor = QComboBox()
        self.executor.addItems(["opencode", "native"])
        self.image = QLineEdit()
        self.attempts = QLineEdit("2,1")
        self.duration = QLineEdit("7200")
        self.attempt_time = QLineEdit("300")
        form.addRow("Coding harness", self.executor)
        form.addRow("Native image ID", self.image)
        form.addRow("Attempts per worker in order", self.attempts)
        form.addRow("Execution budget (seconds)", self.duration)
        form.addRow("Attempt limit (seconds)", self.attempt_time)
        self.buttons(self.execution, ("Compile and preview", self.preview), ("Inspect package file", self.inspect_member),
                     ("Approve and run", self.run))
        self.preview_text = QPlainTextEdit(readOnly=True)
        self.execution.addWidget(self.preview_text)
        self.events = QPlainTextEdit(readOnly=True)
        self.events.setMaximumBlockCount(2000)
        self.execution.addWidget(self.events)

        self.results = self.page("Result")
        self.buttons(self.results, ("Open session", self.open_session), ("Accept result", lambda: self.decide("accept")),
                     ("Reject result", lambda: self.decide("reject")))
        self.report = QPlainTextEdit(readOnly=True)
        self.diff = QPlainTextEdit(readOnly=True)
        self.results.addWidget(self.report)
        self.results.addWidget(self.diff)
        profiles = self.page("Profiles and budget")
        form = QFormLayout()
        profiles.addLayout(form)
        self.mode = QComboBox()
        self.mode.addItems(["LOCAL", "HYBRID", "CLOUD"])
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("Host-only credential for this workflow")
        form.addRow("Execution profile", self.mode)
        form.addRow("Cloud API key", self.key)
        self.policy_text = QPlainTextEdit()
        self.policy_text.setPlainText(json.dumps({
            "budget": {"micros": 0, "tokens": 1_000_000, "requests": 120, "seconds": 7200},
            "endpoint": None, "paid": [],
        }, indent=2))
        profiles.addWidget(self.policy_text)
        self.buttons(profiles, ("Apply profiles and start budget", self.apply_policy),
                     ("Copy profile schema", self.copy_policy_schema))
        self.profile_state = QLabel("Legacy local configuration. Apply to share a workflow budget.")
        self.profile_state.setWordWrap(True)
        profiles.addWidget(self.profile_state)
        self.mode.currentTextChanged.connect(self.invalidate_policy)
        self.policy_text.textChanged.connect(self.invalidate_policy)
        for field in (self.source, self.catalog, self.spec, self.image, self.attempts, self.duration, self.attempt_time,
                      self.architect_model, self.architect_paths, self.question, self.proposal):
            field.textChanged.connect(self.invalidate)
        self.executor.currentTextChanged.connect(self.invalidate)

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
        self.approval = self.chat = self.architect_review = None
        self.preview_text.clear()

    def invalidate_policy(self, *_):
        self.inference = None
        self.invalidate()
        self.profile_state.setText("Apply the edited profile before previewing a workflow.")

    @staticmethod
    def copy_policy_schema():
        QApplication.clipboard().setText(json.dumps(InferencePolicy.model_json_schema(), indent=2))

    def apply_policy(self):
        if self.inference is not None:
            self.status.setText("The displayed policy already has a workflow budget.")
            return
        try:
            raw = json.loads(self.policy_text.toPlainText())
            raw["mode"] = self.mode.currentText()
            policy = InferencePolicy.model_validate_json(json.dumps(raw))
            self.inference = InferenceSession(policy, self.key.text() or None)
        except (ValueError, TypeError):
            self.status.setText("Review the profile schema, HTTPS endpoint, role names, limits and host-only API key.")
            return
        self.key.clear()
        self.invalidate()
        self.profile_state.setText(f"{policy.mode} workflow budget {self.inference.ledger.id}. "
                                   "Cloud requests still require exact context-transfer approval.")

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
            self.key.clear()
            self.inference = None
            self.invalidate()
            super().reject()

    def closeEvent(self, event):
        if self.active:
            event.ignore()
        else:
            super().closeEvent(event)

    def seed(self):
        source, catalog, spec = Path(self.source.text()), Path(self.catalog.text()), self.spec.text().strip()
        self.job(lambda *_: seed_proposal(source, catalog, spec or None), self.show_proposal)

    def open_proposal(self):
        filename, _ = QFileDialog.getOpenFileName(self, "Open planning artifact", filter="JSON (*.json)")
        if filename:
            self.job(lambda *_: import_proposal(_read(Path(filename), 128 * 1024).decode()), self.show_proposal)

    def show_proposal(self, proposal):
        self.proposal.setPlainText(proposal.model_dump_json(indent=2))
        self.tabs.setCurrentIndex(0)

    @staticmethod
    def copy_schema():
        QApplication.clipboard().setText(json.dumps(Proposal.model_json_schema(), indent=2))

    def open_spec_kit(self):
        folder = QFileDialog.getExistingDirectory(self, "Select a Spec Kit feature directory")
        if folder:
            self.job(lambda *_: spec_kit_artifacts(Path(folder)), self.question.setPlainText)

    def plan_chat(self):
        if self.inference or self.mode.currentText() != "LOCAL":
            self.status.setText("Use the structured proposal flow to include planning in the workflow budget.")
            return
        source, spec = Path(self.source.text()), self.spec.text().strip()
        text, model = self.question.toPlainText(), self.architect_model.text().strip()
        def prepare(*_):
            context = milestone_text(source, spec)[0] if spec else ""
            return self.desktop.laboratory.preview(model, text + ("\n\nTracked specification\n" + context if spec else ""),
                                                   tokens=3072, timeout=120)
        self.job(prepare, self.show_chat)

    def show_chat(self, preview):
        self.chat = preview
        self.architect_content.setPlainText(
            f"Local text transfer to {preview.identity.model}\n{preview.identity.digest}\n"
            f"One request, up to {preview.tokens} output tokens, {preview.timeout} seconds\n\n{preview.prompt}"
        )

    def confirm(self, title, digest):
        value, ok = QInputDialog.getText(self, title, f"Type the exact approval digest\n{digest}")
        return ok and value.strip() == digest

    def send_chat(self):
        if not self.chat:
            return
        preview = self.chat
        digest = fingerprint(preview)
        if self.confirm("Approve local architect request", digest) and preview is self.chat:
            self.chat = None
            self.job(lambda _, cancel: self.desktop.laboratory.run(preview, digest, cancel), self.chat_result,
                     cancellable=True)

    def chat_result(self, value):
        row, self.answer = value
        self.architect_content.setPlainText(json.dumps(row, indent=2) + "\n\n" + (self.answer or ""))

    def adopt(self):
        if self.answer:
            answer = self.answer
            self.job(lambda *_: import_proposal(answer), self.show_proposal)

    def preview_architect(self):
        inference = self.inference
        if inference is None:
            self.status.setText("Apply a profile and shared budget first.")
            return
        source, catalog = Path(self.source.text()), Path(self.catalog.text())
        spec, model, objective = self.spec.text().strip(), self.architect_model.text().strip(), self.question.toPlainText()
        paths = tuple(name.strip() for name in self.architect_paths.text().split(",") if name.strip())
        self.job(lambda *_: self.workflow.architect_preview(source, catalog, spec, paths, objective, model, inference),
                 self.show_architect_preview)

    def show_architect_preview(self, review):
        self.architect_review = review
        paid = self.inference.policy.model("architect")
        destination = f"{self.inference.policy.endpoint} · {paid.model}" if paid else review.identity.model
        self.architect_content.setPlainText(f"Send exact text to {destination}\n"
                                            f"Approval digest {fingerprint(review)}\n\n{review.prompt}")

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
            self.job(lambda _, cancel: self.workflow.generate_proposal(review, digest, catalog, inference, cancel),
                     self.show_proposal, cancellable=True)

    def preview(self):
        source_text, catalog_text = self.source.text().strip(), self.catalog.text().strip()
        raw = self.proposal.toPlainText()
        executor, image = self.executor.currentText(), self.image.text().strip()
        attempts, duration, attempt_time = self.attempts.text(), self.duration.text(), self.attempt_time.text()
        inference = self.inference
        if inference is None and self.mode.currentText() != "LOCAL":
            self.status.setText("Apply the selected cloud profile and shared budget first.")
            return
        def prepare(*_):
            if not source_text or not catalog_text:
                raise GateError("Select the source repository and verification catalog")
            source, catalog = Path(source_text), Path(catalog_text)
            package = compile_proposal(source, import_proposal(raw), catalog)
            preview = self.workflow.preview(source, package, executor=executor, native_image=image or None,
                                            attempts=tuple(int(x) for x in attempts.split(",")),
                                            seconds=int(duration), attempt_seconds=int(attempt_time), inference=inference)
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
                    "generated edits and relevant verification diagnostics on paid attempts. Review exact scopes above."
                )
        self.preview_text.setPlainText(json.dumps(data, indent=2))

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
            self.events.clear()
            self.job(lambda emit, cancel: self.workflow.run(preview, package, digest, cancel, emit, inference),
                     self.show_result, cancellable=True)

    def open_session(self):
        identifier, ok = QInputDialog.getText(self, "Open local workflow session", "Session ID", text=self.session or "")
        if ok and identifier.strip():
            self.session, self.result = identifier.strip(), None
            self.job(lambda *_: self.workflow.inspect(identifier.strip()), self.show_result)

    def show_result(self, value):
        progress, result, report, patch, verdict, operator = value
        self.result = (result, operator) if result and not verdict else None
        decision = f"\nOperator decision: {verdict.decision}\n" if verdict else ""
        self.report.setPlainText(f"{progress.outcome}\n{decision}Provider bill unavailable.\n\n{report}")
        self.diff.setPlainText(patch)
        self.tabs.setCurrentIndex(3)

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
                return self.workflow.inspect(decision.session)
            self.job(save, self.show_result)
