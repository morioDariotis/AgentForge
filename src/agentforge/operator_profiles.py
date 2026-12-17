"""Desktop forms for the execution combinations supported by AF07."""

import http.client
import json
import re
from threading import Event

from .gate_engine import redact
from .gate_spec import GateError
from .inference import (
    LOCAL_ENDPOINT,
    InferencePolicy,
    PaidModel,
    SpendLimit,
    endpoint_parts,
)
from .providers import probe_ollama
from .repository import _directory, _entry

# isort: split
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGridLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
)

ROLES = ("architect", "implementation", "repair", "escalation")
OFF = "Off"
OLLAMA = "Ollama"
CLOUD = "Configured cloud provider"
GENERIC = "OpenAI-compatible"
DEEPSEEK = "DeepSeek"
NATIVE_IMAGE = "sha256:3a9c8d3df34e59160e26c25896bd9d11ac2576a88f6132014d3e27f19cd7d13c"
PROVIDERS = {
    "LOCAL": ((OLLAMA,), (OLLAMA,), (OFF, OLLAMA), (OFF, OLLAMA)),
    "HYBRID": ((OLLAMA, CLOUD), (OLLAMA,), (OFF, OLLAMA), (CLOUD,)),
    "CLOUD": ((CLOUD,), (CLOUD,), (OFF, CLOUD), (OFF,)),
}


def spin(low, high, value):
    widget = QSpinBox()
    widget.setRange(low, high)
    widget.setValue(value)
    return widget


def dollars(value):
    widget = QDoubleSpinBox()
    widget.setDecimals(6)
    widget.setRange(0, 1000)
    widget.setPrefix("$")
    widget.setValue(value)
    return widget


def micros(field):
    return round(field.value() * 1_000_000)


def check_cloud(endpoint, key, expected, cancel: Event):
    host, port, path = endpoint_parts(endpoint)
    if not re.fullmatch(r"[!-~]{1,2048}", key or ""):
        raise GateError("Enter the API key before checking the provider.")
    if cancel.is_set():
        raise GateError("Provider check cancelled.")
    connection = http.client.HTTPSConnection(host, port, timeout=5)
    try:
        connection.request("GET", path.removesuffix("/chat/completions") + "/models",
                           headers={"Authorization": "Bearer " + key})
        with connection.getresponse() as response:
            if response.status != 200:
                raise GateError(f"Provider model listing returned HTTP {response.status}.")
            body = response.read(262_145)
        if len(body) > 262_144:
            raise GateError("Provider model listing exceeds the supported size.")
        document = json.loads(body)
        values = document.get("data") if isinstance(document, dict) else None
        if not isinstance(values, list):
            raise GateError("Provider model listing returned an invalid inventory.")
        models = tuple(dict.fromkeys(row["id"] for row in values if isinstance(row, dict)
                                     and isinstance(row.get("id"), str) and len(row["id"]) <= 128
                                     and redact(row["id"]) == row["id"]))
        if expected and expected not in models:
            raise GateError("The credentials worked, but the selected model was absent from the model listing.")
        return models
    finally:
        connection.close()


class OperatorProfiles:
    def __init__(self, dialog):
        self.ui = dialog
        self.local_models = ()
        providers = dialog.page("Providers")
        form = QFormLayout()
        providers.addLayout(form)
        form.addRow("Local Ollama endpoint", QLabel(LOCAL_ENDPOINT))
        self.local_status = QLabel("Discover installed local models.")
        form.addRow("Local models", self.local_status)
        dialog.buttons(providers, ("Discover Ollama models", self.discover_local))
        self.provider = QComboBox()
        self.provider.addItems([DEEPSEEK, GENERIC])
        self.endpoint = QLineEdit()
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.model = QComboBox()
        self.model.setEditable(True)
        self.input_rate, self.output_rate = dollars(0), dollars(0)
        self.token_field = QComboBox()
        self.token_field.addItems(["max_tokens", "max_completion_tokens"])
        for label, field in (("Cloud provider", self.provider), ("HTTPS endpoint", self.endpoint), ("API key", self.key),
                             ("Available or custom model", self.model), ("Input USD per million", self.input_rate),
                             ("Output USD per million", self.output_rate), ("Output limit parameter", self.token_field)):
            form.addRow(label, field)
        self.rate_notice = QLabel("Flash peak cache-miss and output rates verified 2026-12-16. Recheck before launch.")
        self.rate_notice.setWordWrap(True)
        providers.addWidget(self.rate_notice)
        dialog.buttons(providers, ("Check cloud model listing", self.discover_cloud))
        providers.addStretch()

        profiles = dialog.page("Agents and budget")
        form = QFormLayout()
        profiles.addLayout(form)
        self.mode = QComboBox()
        self.mode.addItems(list(PROVIDERS))
        self.harness = QComboBox()
        self.harness.addItems(["opencode", "native"])
        self.money = dollars(1)
        self.tokens = spin(1, 100_000_000, 8_500_000)
        self.requests = spin(1, 1000, 8)
        self.seconds = spin(60, 86400, 1800)
        self.timeout = spin(10, 300, 180)
        for label, field in (("Preset", self.mode), ("Coding harness", self.harness), ("Budget USD", self.money),
                             ("Token budget", self.tokens), ("Request budget", self.requests),
                             ("Workflow time (seconds)", self.seconds), ("Coding attempt timeout (seconds)", self.timeout)):
            form.addRow(label, field)
        grid = QGridLayout()
        profiles.addLayout(grid)
        for col, label in enumerate(("Role", "Provider", "Model", "Attempts", "Input ceiling", "Output ceiling")):
            grid.addWidget(QLabel(label), 0, col)
        self.roles = {}
        for row, name in enumerate(ROLES, 1):
            provider, model = QComboBox(), QComboBox()
            model.setEditable(True)
            attempts = spin(1, 4, 1)
            context, output = spin(1024, 2_000_000, 1_048_576), spin(1, 4096, 4096 if name == "architect" else 1024)
            fields = (provider, model, attempts, context, output)
            self.roles[name] = fields
            grid.addWidget(QLabel(name.capitalize()), row, 0)
            for col, field in enumerate(fields, 1):
                grid.addWidget(field, row, col)
            attempts.setEnabled(name != "architect")
            provider.currentTextChanged.connect(lambda _, role=name: self.refresh_model(role))
            model.currentTextChanged.connect(dialog.invalidate_policy)
            for field in (attempts, context, output):
                field.valueChanged.connect(dialog.invalidate_policy)
        self.saved = QComboBox()
        form.addRow("Saved profile", self.saved)
        dialog.buttons(profiles, ("Save as…", self.save_as), ("Load", self.load),
                       ("Duplicate…", self.duplicate), ("Rename…", self.rename))
        dialog.buttons(profiles, ("Apply profiles and start budget", dialog.apply_policy))
        self.state = QLabel("Choose a preset and apply it before planning.")
        self.state.setWordWrap(True)
        profiles.addWidget(self.state)
        self.mode.currentTextChanged.connect(self.refresh_roles)
        self.provider.currentTextChanged.connect(self.provider_preset)
        for field in (self.money, self.tokens, self.requests, self.seconds, self.timeout, self.input_rate, self.output_rate):
            field.valueChanged.connect(dialog.invalidate_policy)
        for field in (self.harness, self.model, self.token_field):
            field.currentTextChanged.connect(dialog.invalidate_policy)
        self.endpoint.textChanged.connect(dialog.invalidate_policy)
        self.key.textEdited.connect(dialog.invalidate_policy)
        self.provider_preset()
        self.refresh_roles()
        self.refresh_saved()
        if self.ui.desktop.saved_selection("profile") == self.saved.currentText() and self.saved.currentText():
            self.load()

    def provider_preset(self):
        flash = self.provider.currentText() == DEEPSEEK
        self.endpoint.setText("https://api.deepseek.com" if flash else "")
        self.endpoint.setReadOnly(flash)
        self.model.clear()
        self.model.addItems(["deepseek-flash"] if flash else [""])
        self.model.setEditable(not flash)
        self.input_rate.setValue(.30 if flash else 0)
        self.output_rate.setValue(1.20 if flash else 0)
        self.token_field.setCurrentText("max_tokens" if flash else "max_completion_tokens")
        self.token_field.setEnabled(not flash)
        self.rate_notice.setVisible(flash)
        self.key.clear()
        self.refresh_roles()

    def refresh_roles(self):
        for (role, fields), allowed in zip(self.roles.items(), PROVIDERS[self.mode.currentText()], strict=True):
            provider = fields[0]
            old = provider.currentText()
            provider.blockSignals(True)
            provider.clear()
            provider.addItems(allowed)
            if old in allowed:
                provider.setCurrentText(old)
            provider.blockSignals(False)
            self.refresh_model(role)
        old = self.harness.currentText()
        self.harness.clear()
        self.harness.addItems(["opencode", "native"] if self.mode.currentText() == "LOCAL" else ["opencode"])
        if old:
            self.harness.setCurrentText(old)
        self.ui.invalidate_policy()

    def refresh_model(self, role):
        provider, model, _, context, output = self.roles[role]
        old, selected = model.currentText(), provider.currentText()
        paid = selected == CLOUD
        flash = paid and self.provider.currentText() == DEEPSEEK
        model.setEditable(not flash)
        model.clear()
        if flash:
            model.addItem("deepseek-flash")
        elif paid:
            model.addItems([self.model.itemText(i) for i in range(self.model.count())])
            model.setCurrentText(old or self.model.currentText())
        elif selected == OLLAMA:
            model.addItems(self.local_models)
            if old and (not self.local_models or old in self.local_models):
                model.setCurrentText(old)
        model.setEnabled(selected != OFF)
        context.setEnabled(paid)
        output.setEnabled(paid)
        self.ui.invalidate_policy()

    def discover_local(self):
        def display(found):
            self.local_models = tuple(row.name for row in found.models)
            self.local_status.setText(found.problem or f"{len(self.local_models)} installed models")
            for role in ROLES:
                self.refresh_model(role)

        self.ui.job(lambda *_: probe_ollama(LOCAL_ENDPOINT, approved=True), display)

    def discover_cloud(self):
        ep, key = self.endpoint.text().strip(), self.key.text()
        if not self.ui.ask("Check provider", f"Send the API key to {ep} for a model listing? This sends no prompt."):
            return
        expected = "deepseek-flash" if self.provider.currentText() == DEEPSEEK else ""
        def display(models):
            if not expected:
                self.model.addItems([model for model in models if self.model.findText(model) == -1])
            for role in ROLES:
                self.refresh_model(role)
            self.state.setText(f"Provider authenticated. {len(models)} advertised models.")
        self.ui.job(lambda _, cancel: check_cloud(ep, key, expected, cancel), display)

    def configuration(self):
        mode = self.mode.currentText()
        local, paid, attempts = [], [], []
        flash = self.provider.currentText() == DEEPSEEK
        architect = ""
        for role, (provider, model, count, context, output) in self.roles.items():
            service, name = provider.currentText(), model.currentText().strip()
            if service == OFF:
                continue
            if not name or redact(name) != name:
                raise GateError(f"Select the {role} model.")
            if service == CLOUD:
                if not self.input_rate.value() or not self.output_rate.value():
                    raise GateError("Enter positive reviewed input and output prices for cloud budget enforcement.")
                paid.append(PaidModel(role=role, model=name, input_ceiling=context.value(),
                                      output_ceiling=output.value(), input_micros_per_million=micros(self.input_rate),
                                      output_micros_per_million=micros(self.output_rate),
                                      token_field=self.token_field.currentText(),
                                      protocol="deepseek-flash-non-thinking" if flash else None))
            elif role == "architect":
                architect = name
            else:
                local.append(name)
            if role != "architect":
                attempts.append(count.value())
        if len(set(local)) != len(local):
            raise GateError("For repeated attempts on one local model, increase its attempt count.")
        policy = InferencePolicy(mode=mode, endpoint=self.endpoint.text().strip() if paid else None, paid=tuple(paid),
                                 budget=SpendLimit(micros=micros(self.money), tokens=self.tokens.value(),
                                                   requests=self.requests.value(), seconds=self.seconds.value()))
        return policy, tuple(local), architect, tuple(attempts), self.harness.currentText(), self.timeout.value()

    def store(self):
        directory = self.ui.desktop.local_state
        path = directory / "execution-profiles.ini"
        if directory.exists():
            _directory(directory)
            info = _entry(path, directory=False, missing=True)
            if info and (info.st_nlink != 1 or info.st_size > 512_000):
                raise GateError("Local execution profile storage is unsafe or oversized.")
        return QSettings(str(path), QSettings.Format.IniFormat)

    def refresh_saved(self):
        self.saved.clear()
        try:
            self.saved.addItems(self.store().childKeys())
            selected = self.ui.desktop.saved_selection("profile")
            if self.saved.findText(selected) >= 0:
                self.saved.setCurrentText(selected)
        except ValueError:
            self.state.setText("Local execution profile storage could not be opened safely.")

    def profile_data(self):
        self.configuration()
        if self.endpoint.text().strip():
            endpoint_parts(self.endpoint.text().strip())
        return {
            "mode": self.mode.currentText(), "provider": self.provider.currentText(), "endpoint": self.endpoint.text(),
            "cloud_model": self.model.currentText(), "harness": self.harness.currentText(),
            "token_field": self.token_field.currentText(), "input": self.input_rate.value(),
            "output": self.output_rate.value(), "money": self.money.value(), "tokens": self.tokens.value(),
            "requests": self.requests.value(), "seconds": self.seconds.value(), "timeout": self.timeout.value(),
            "roles": {name: [fields[0].currentText(), fields[1].currentText(), *(f.value() for f in fields[2:])]
                      for name, fields in self.roles.items()},
        }

    def save_as(self):
        self.save_named("Save execution profile", self.profile_data)

    def duplicate(self):
        current = self.saved.currentText()
        if current:
            self.save_named("Duplicate execution profile", lambda: json.loads(self.store().value(current)))

    def rename(self):
        current = self.saved.currentText()
        if current and self.save_named("Rename execution profile", lambda: json.loads(self.store().value(current))):
            self.store().remove(current)
            self.refresh_saved()

    def save_named(self, title, payload):
        name, ok = self.ui.ask_text(title, "Profile name")
        if not ok:
            return False
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,59}", name):
            self.state.setText("Choose a unique profile name using letters, numbers, spaces or punctuation ._-")
            return False
        try:
            settings = self.store()
            if settings.contains(name):
                raise GateError("Choose a unique profile name.")
            content = json.dumps(payload())
            key = self.key.text()
            if redact(content) != content or (key and (key in name or key in content)):
                raise GateError("Remove sensitive profile text before saving.")
            settings.setValue(name, content)
            settings.sync()
            if settings.status() != QSettings.Status.NoError:
                raise GateError("Could not write profiles to local application data.")
        except (ValueError, OSError):
            self.state.setText("Review the profile, model selections and local settings location.")
            return False
        self.refresh_saved()
        self.saved.setCurrentText(name)
        self.ui.desktop.save_selection("profile", name)
        return True

    def load(self):
        name = self.saved.currentText()
        if not name:
            return
        try:
            data = json.loads(self.store().value(name))
            self.provider.setCurrentText(data["provider"])
            self.mode.setCurrentText(data["mode"])
            self.endpoint.setText(data["endpoint"])
            self.model.setCurrentText(data["cloud_model"])
            self.harness.setCurrentText(data["harness"])
            self.token_field.setCurrentText(data["token_field"])
            for field in ("money", "tokens", "requests", "seconds", "timeout"):
                getattr(self, field).setValue(data[field])
            self.input_rate.setValue(data["input"])
            self.output_rate.setValue(data["output"])
            for role, fields in self.roles.items():
                service, model, *limits = data["roles"][role]
                fields[0].setCurrentText(service)
                fields[1].setCurrentText(model)
                for field, value in zip(fields[2:], limits, strict=True):
                    field.setValue(value)
            self.key.clear()
            self.ui.desktop.save_selection("profile", name)
            self.state.setText("Profile loaded. Enter any required API credential, then apply.")
        except (ValueError, KeyError, TypeError):
            self.state.setText("The saved profile could not be loaded.")
