"""Three-step desktop review for a disposable text-file experiment."""

from .gate_engine import redact
from .gate_spec import fingerprint
from .guided_experiment import Experiment

# isort: split
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)


class ExperimentDialog(QDialog):
    def __init__(self, desktop, record, submit):
        super().__init__(desktop)
        self.setWindowTitle("New disposable experiment")
        self.resize(690, 620)
        self.record = record
        self.submit = submit
        self.reviewed = None
        self.pages = QStackedWidget()
        layout = QVBoxLayout(self)
        self.step = QLabel()
        layout.addWidget(self.step)
        layout.addWidget(self.pages)
        task = self._page()
        self.name = QLineEdit("Revise a note")
        self.objective = QPlainTextEdit("Replace the contents of note.txt with the reviewed expected text.")
        self.path = QLineEdit("note.txt")
        self.starting = QPlainTextEdit("before")
        self.expected = QPlainTextEdit("after")
        self.newline = QComboBox()
        self.newline.addItems(("LF", "CRLF", "None"))
        self.encoding = QComboBox()
        self.encoding.addItems(("UTF-8", "UTF-8 with BOM"))
        for label, field in (("Experiment name", self.name), ("Objective", self.objective),
                             ("Only writable file", self.path), ("Starting text", self.starting),
                             ("Expected text", self.expected), ("Final newline", self.newline),
                             ("Encoding", self.encoding)):
            task.addRow(label, field)
        task.addRow(QLabel("Gate: exact file bytes. Use Projects for reviewed pytest or Ruff inputs."))
        for field in (self.objective, self.starting, self.expected):
            field.setMaximumHeight(80)
            field.setTabChangesFocus(True)
        agent = self._page()
        settings = record.settings
        agent.addRow("Local model chain", QLabel(" → ".join(settings.chain)))
        agent.addRow("Coding image", QLabel(settings.coding.description))
        agent.addRow("Toolchain", QLabel(f"OpenCode {settings.coding.opencode}"))
        agent.addRow("Limits", QLabel("300 s per attempt, 64 KiB output, 16 KiB context."))
        agent.addRow("Network", QLabel("Docker network disabled. Local relay only."))
        review = self._page()
        self.summary = QPlainTextEdit()
        self.summary.setReadOnly(True)
        review.addRow(self.summary)
        self.message = QLabel()
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        buttons = QHBoxLayout()
        self.back = QPushButton("Back")
        self.back.clicked.connect(lambda: self._step(self.pages.currentIndex() - 1))
        self.next = QPushButton()
        self.next.setProperty("primary", True)
        self.next.clicked.connect(self.advance)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(self.back)
        buttons.addStretch()
        buttons.addWidget(cancel)
        buttons.addWidget(self.next)
        layout.addLayout(buttons)
        self._step(0)

    def _page(self):
        page = QWidget()
        self.pages.addWidget(page)
        return QFormLayout(page)

    def _step(self, index):
        self.pages.setCurrentIndex(index)
        self.step.setText(("Task · 1 of 3", "Agents · 2 of 3", "Review · 3 of 3")[index])
        self.back.setEnabled(index > 0)
        self.next.setText(("Review agents", "Review setup", "Approve experiment setup")[index])
        self.message.clear()

    def _spec(self):
        return Experiment(
            name=self.name.text().strip(), objective=self.objective.toPlainText().strip(), path=self.path.text().strip(),
            starting=self.starting.toPlainText(), expected=self.expected.toPlainText(), newline=self.newline.currentText(),
            encoding=self.encoding.currentText(), environment=self.record.digest,
        )

    def advance(self):
        index = self.pages.currentIndex()
        try:
            if index == 0:
                self._spec().validate_task()
            elif index == 1:
                self.reviewed = self._spec()
                spec, settings = self.reviewed, self.record.settings
                spec.validate_task()
                root, config = spec.locations(settings)
                self.summary.setPlainText(
                    f"{spec.name}\n{spec.objective}\n\n"
                    f"Plan: one required task, LAB.01, with no prerequisites.\n"
                    f"Read and write: {spec.path} only\nLocal relay: 127.0.0.1:11434\n\n"
                    f"Starting text:\n{spec.starting}\n\nExpected text:\n{spec.expected}\n\n"
                    f"Exact byte encoding: {spec.encoding}. Final newline: {spec.newline}.\n"
                    f"Required gate: SHA-256 {spec.expected_digest}\n\n"
                    f"Model chain: {' → '.join(settings.chain)}\nImage: {settings.coding.id}\n"
                    f"OpenCode: {settings.coding.opencode}\n\nRepository: {root}\nControl: {config.parent}\n"
                    f"Reviewer: {settings.operator}\nSetup digest: {fingerprint(spec)}\n\n"
                    "This records plan, gate, capability and task approvals. Launch requires a separate preview."
                )
            else:
                self.submit(self, self.reviewed)
                return
        except ValueError as exc:
            self.message.setText(redact(str(exc))[:1024])
            return
        self._step(index + 1)

    def failed(self, reason):
        self.setEnabled(True)
        self.message.setText(reason)
        self.reviewed = None
        self.next.setEnabled(False)
        self.back.setEnabled(True)
