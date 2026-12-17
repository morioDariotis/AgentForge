import base64
import hashlib
import json
import os
import shutil
import time
from importlib import import_module
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

pytest.importorskip("pydantic")
development = import_module("agentforge.development_session")
runner = import_module("agentforge.session_runner")
packages = import_module("test_development_package")
settings = import_module("agentforge.workspace_settings")
engine = import_module("agentforge.gate_engine")
worktrees = import_module("agentforge.worktree")
runtime = import_module("agentforge.runtime")
adapter = import_module("agentforge.docker_adapter")
codec = import_module("agentforge.workspace_bundle")
verifier = import_module("agentforge.isolated_verifier")
session_cli = import_module("agentforge.session_cli")
session_results = import_module("agentforge.session_results")
transport = import_module("agentforge.local_transport")
workflow = import_module("agentforge.workflow")
inference_module = import_module("agentforge.inference")
inference_fixture = import_module("test_inference")

PILOT_ATTRIBUTES = b"* text=auto\n*.py text eol=lf\n*.json text eol=lf\n*.md text eol=lf\n*.ps1 text eol=crlf\n"
POWERSHELL_BLOB = b"Write-Output 'fixture'\n"


def test_model_protocol_progress_does_not_invent_verification():
    record = SimpleNamespace(classification="implementation_failure",
                             result=SimpleNamespace(protocol_failure="invalid_call_count"))
    assert runner._failure_progress(record) == "Model protocol FAIL · invalid_call_count · no candidate exported"
    record.result.protocol_failure = "arbitrary text"
    assert runner._failure_progress(record) == "Implementation FAIL · no independent verification"
    record.classification = "candidate_failure"
    assert runner._failure_progress(record) == "Verification FAIL · retained failed candidate"


MODULES = {
    "src/records.py": b"from dataclasses import dataclass\n\n\n@dataclass(frozen=True)\nclass Record:\n"
                      b"    name: str\n    count: int\n",
    "src/validation.py": b"from records import Record\n\n\ndef make_record(name, count):\n"
                         b"    if not isinstance(name, str) or not name.strip() or type(count) is not int or count < 1:\n"
                         b"        raise ValueError('invalid record')\n    return Record(name.strip(), count)\n",
    "src/metrics.py": b"def totals(records):\n    counts = {}\n    for record in records:\n"
                      b"        counts[record.name] = counts.get(record.name, 0) + record.count\n    return counts\n",
    "src/report.py": b"def render(counts):\n    return ''.join(f'{name}: {counts[name]}\\n' for name in sorted(counts))\n",
    "src/api.py": b"from metrics import totals\nfrom report import render\nfrom validation import make_record\n\n\n"
                  b"def build_report(rows):\n    return render(totals(make_record(name, count) for name, count in rows))\n",
}


@pytest.fixture
def session_factory(tmp_path, monkeypatch, request):
    real_verifier = os.environ.get("AF05_VERIFY_REAL")
    docker = Path(shutil.which("docker")).resolve(strict=True) if real_verifier else tmp_path / "docker.exe"
    if not real_verifier:
        docker.write_bytes(b"fixture")
    tool = settings.Tool.inspect(str(docker))
    git = settings.Tool.inspect(str(Path(shutil.which("git")).resolve(strict=True)))
    folders = [tmp_path / name for name in ("source", "git", "project-default", "controls", "sessions", "probe")]
    for folder in folders:
        folder.mkdir()
    root, git_state, projects, controls, sessions, probe = folders
    manager = worktrees.Worktrees(git_state)
    manager._git(root, "init", "-b", "fixture")
    (root / "README.md").write_bytes(b"# Controlled project\n")
    if getattr(request, "param", False):
        (root / ".gitattributes").write_bytes(PILOT_ATTRIBUTES)
        (root / "check.ps1").write_bytes(POWERSHELL_BLOB.replace(b"\n", b"\r\n"))
    manager._git(root, "add", "--", ".")
    manager._git(root, "commit", "-m", "Fixture baseline")
    baseline = manager._git(root, "rev-parse", "HEAD").stdout.decode().strip()
    image = settings.CodingImage(id="sha256:" + "1" * 64, description="Fixture", opencode="2.4.3",
                                 binary_digest="2" * 64)
    reviewed = settings.DesktopSettings(
        operator="Fixture operator", projects=str(projects), controls=str(controls),
        git=git, docker=tool, ollama=None, ollama_version="fixture", coding=image, chain=("fast", "strong"),
        verifier=settings.VerifierImage(id=real_verifier or "sha256:" + "3" * 64, python="3.12.16",
                                        pytest="9.2.0", ruff="0.17.6"),
    )
    trace, responses = [], []

    def identify(endpoint, model):
        return development.LocalIdentity(endpoint=endpoint, version="fixture", model=model,
                                         digest=("d" if model == "fast" else "e") * 64, size=1, context_length=8192)

    monkeypatch.setattr(adapter, "observe_identity", identify)

    class ControlledDocker(runner.DockerBackend):
        def discover(self):
            return True

        def supports_workspace_bundle(self, selected):
            return selected == image.id

        def toolchain(self, selected):
            return image.opencode, image.binary_digest

        def _image_allowed(self, selected):
            return selected == image.id or (super()._image_allowed(selected) if real_verifier
                                           else selected == reviewed.verifier.id)

        def run_offline(self, selected, argv, timeout, limit, cancel):
            if real_verifier:
                return super().run_offline(selected, argv, timeout, limit, cancel)
            version = getattr(reviewed.verifier, argv[-1])
            return engine.ProcessResult("EXITED", 0, stdout=f"3.12.16\n{version}\n".encode(), process_state="COMPLETED")

        def run_verifier(self, run_id, selected, argv, inputs, timeout, limit, cancel):
            if real_verifier:
                return super().run_verifier(run_id, selected, argv, inputs, timeout, limit, cancel)
            _, _, kind, _, _, nodes = json.loads(argv[-1])
            paths = tuple(path for path in MODULES if (inputs / path).is_file())
            passed = bool(paths) and all((inputs / path).read_bytes() == MODULES[path] for path in paths)
            header = verifier._READY
            if kind == "pytest":
                reports = [[node, phase, "failed" if not passed and phase == "call" else "passed", False]
                           for node in nodes for phase in ("setup", "call", "teardown")]
                header += verifier._SUMMARY + json.dumps(
                    {"collected": nodes, "reports": reports}, separators=(",", ":"),
                ).encode() + b"\n"
            return engine.ProcessResult("EXITED", 0 if passed else 1, stderr=header, process_state="COMPLETED")

        def run_workspace(self, run_id, selected, argv, *, identity, timeout, limit, cancel, persist, seed, progress):
            assert (self.state / (run_id + ".consumed")).is_file()
            material = json.loads(seed)
            prompt = json.loads(material["prompt"])
            payload = codec.decode(json.dumps(material["files"]).encode())
            assert all(not name.startswith(("verification/", "af-package/")) for name in payload)
            trace.append((identity.model, prompt, tuple(material["writes"]), dict(payload)))
            provider_text = None
            if self.inference:
                # The controlled worker sends its bound task prompt over the host route.
                stage = "escalation" if identity.model == "af-cloud-escalation" else "implementation"
                simulated = getattr(responses[0], "result", None) if responses else None
                turns = simulated.inference["forwarded"] if isinstance(simulated, transport.AttachedResult) else 1
                for _ in range(turns):
                    output = bytearray()
                    self.inference.exchange(
                        identity, stage, identity.endpoint, identity.model, "POST", "/v1/chat/completions",
                        json.dumps({"model": identity.model, "messages": [{"role": "user", "content": material["prompt"]}],
                                    "max_tokens": 500}).encode(), timeout=10, cancel=cancel,
                        start=lambda _: None, write=output.extend,
                    )
                provider_text = json.loads(output)["choices"][0]["message"]["content"]
                assert b"fixture-openai-credential" not in seed
            def cleanup_record(response):
                owner = self.state / run_id
                owner.mkdir()
                workspace = {"run_id": run_id, "writer": run_id, "resources_removed": True}
                result = getattr(response, "result", None)
                if isinstance(result, transport.AttachedResult):
                    writer, probe, exporter = [uuid4().hex for _ in range(3)]
                    workspace.update(writer=writer, probe=probe, exporter=exporter, workspace_probe=True,
                                     state="WORKSPACE_FAILED")
                    for item in (writer, probe):
                        folder = self.state / item
                        folder.mkdir()
                        self._store(folder / "lifecycle.json", {"run_id": item, "image": selected, "state": "REMOVED",
                                    "transport_uncertain": item == writer and result.process_state == "UNCERTAIN"})
                    self._write_diagnostics(self.state / writer, result, "removed")
                self._store(owner / "workspace.json", workspace)

            for name in material["writes"]:
                response = provider_text.encode() if provider_text is not None and not responses else responses.pop(0)
                if isinstance(response, dict):
                    payload.update(response)
                elif isinstance(response, Exception):
                    cleanup_record(response)
                    raise response
                else:
                    payload[name] = response
            event = base64.b64encode(b'{"type":"step_finish","part":{}}')
            observation = engine.ProcessResult("EXITED", 0, stderr=b"AF03_EVENT " + event, process_state="COMPLETED")
            try:
                return {"evidence": persist(observation, codec.encode(payload)), "resources_removed": True}
            except adapter.ExportRejected as exc:
                cleanup_record(exc)
                raise

    monkeypatch.setattr(runner, "DockerBackend", ControlledDocker)

    def factory(tasks=1, *, realistic=False, unpackaged=False, **options):
        if unpackaged:
            return root, reviewed, trace, responses
        if realistic:
            package_root = tmp_path / "package"
            template = Path(__file__).parents[1] / "examples/af05/report-pipeline"
            for name, data in packages.package.scan(template).items():
                if name == "manifest.toml":
                    continue
                path = package_root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            session_cli.seal_package(package_root, root, "realistic", "Controlled report pipeline", "1.0")
        else:
            package_root = packages.write_package(tmp_path / "package", baseline=baseline, tasks=tasks,
                                                  mutate=options.pop("mutate", None))
        package = packages.package.load_package(package_root)
        options.setdefault("max_seconds", 3600)
        preview = development.make_preview(root, package, reviewed, ControlledDocker(docker, probe),
                                           identify=identify, **options)
        files = development.SessionFiles(sessions, preview.id)
        human = runtime.Review(reviewer=reviewed.operator, reference="exact-session-approval")
        authorization = files.authorize(preview, package, settings.fingerprint(preview), human)
        return files, authorization, package, trace, responses

    return factory


def test_workbench_new_objective_without_package(session_factory, tmp_path, monkeypatch):
    widgets = pytest.importorskip("PySide6.QtWidgets")
    desktop = import_module("agentforge.desktop")
    dialogs = import_module("agentforge.workflow_dialog")
    application = widgets.QApplication.instance() or widgets.QApplication(["AgentForge", "-platform", "offscreen"])
    source, reviewed, trace, _ = session_factory(unpackaged=True)
    window = desktop.Desktop(source, None, local_state=tmp_path / "desktop")
    window._projects_list(window.library.remember(source, None))
    window.open_workbench_project()
    dialog = window.workflow_dialog
    assert window.pages.currentWidget() is dialog and not dialog.isWindow()
    assert not (tmp_path / "package").exists()
    calls = []
    task = {"title": "Immutable record", "objective": "Create a frozen record type",
            "writes": ["src/records.py"], "reads": [], "acceptance": ["Record has name and count"],
            "instructions": "Expose a frozen dataclass Record(name, count)."}
    fixture = (
        "import subprocess\nimport sys\n\n\n"
        "def test_record():\n"
        "    code = \"import sys; sys.path.insert(0, '/workspace/src'); from records import Record; "
        "r = Record('name', 2); assert (r.name, r.count) == ('name', 2)\"\n"
        "    assert subprocess.run([sys.executable, '-IB', '-c', code], timeout=5).returncode == 0\n"
    )
    checks = [
        {"id": "behavior", "kind": "pytest", "inputs": ["src/records.py", "verification/test_record.py"],
         "targets": ["verification/test_record.py"], "required_tests": ["verification/test_record.py::test_record"]},
        {"id": "lint", "kind": "ruff", "inputs": ["src/records.py"], "targets": ["src/records.py"]},
        {"id": "negative-baseline", "kind": "file", "path": "src/records.py",
         "text": MODULES["src/records.py"].decode()},
    ]
    proposal = {"name": "Records feature", "architecture": "A small pure Python record.",
                "requirements": "Expose the immutable record.", "tasks": [task]}
    verification = {"task_gates": [checks], "final": checks,
                    "fixtures": [{"path": "verification/test_record.py", "contents": fixture}]}

    def cloud(host, port, path, body, *, authorization, start, write, **_):
        request = json.loads(body)
        assert authorization == "fixture-openai-credential" and request["model"] == "deepseek-flash"
        calls.append(request["messages"][0]["content"])
        text = {1: "Clarify the record fields.", 2: json.dumps(proposal), 3: json.dumps(verification),
                4: "VALUE = 0\n"}.get(
            len(calls), MODULES["src/records.py"].decode())
        start("application/json")
        write(json.dumps({"model": "deepseek-flash", "choices": [{"message": {"role": "assistant", "content": text},
                                                                 "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": 130, "completion_tokens": 47}}).encode())

    def settled():
        deadline = time.monotonic() + 180
        while dialog.active is not None and time.monotonic() < deadline:
            application.processEvents()
            time.sleep(.01)
        assert dialog.active is None, dialog.status.text()

    monkeypatch.setattr(dialogs, "InferenceSession",
                        lambda policy, key: inference_module.InferenceSession(policy, key, send_cloud=cloud))
    monkeypatch.setattr(dialog.workflow.settings, "load", lambda: SimpleNamespace(settings=reviewed))
    monkeypatch.setattr(workflow, "DockerBackend", runner.DockerBackend)
    approvals = []
    monkeypatch.setattr(dialog, "confirm", lambda title, digest: approvals.append((title, digest)) or True)
    buttons = {button.text(): button for button in dialog.findChildren(widgets.QPushButton)}
    before = development.source_snapshot(source)
    try:
        dialog.planning_mode.setCurrentText("New objective")
        dialog.question.setPlainText("Create an immutable Python record with name and count.")
        dialog.profiles.mode.setCurrentText("CLOUD")
        dialog.profiles.roles["implementation"][2].setValue(2)
        dialog.profiles.key.setText("fixture-openai-credential")
        buttons["Apply profiles and start budget"].click()
        buttons["Suggest tracked context"].click()
        settled()
        assert dialog.context.topLevelItemCount() and dialog.context_baseline == before.head
        buttons["Preview requirements discussion"].click()
        settled()
        assert not calls
        buttons["Approve and send"].click()
        settled()
        assert "Clarify" in dialog.architect_content.toPlainText()
        buttons["Preview structured proposal"].click()
        settled()
        buttons["Approve and send"].click()
        settled()
        assert dialog.objective_draft and dialog.proposal.tasks[0].writes == ("src/records.py",), dialog.status.text()
        buttons["Preview verification authoring"].click()
        settled()
        buttons["Approve and send"].click()
        settled()
        assert dialog.catalog_review and "test_record" in dialog.verification_summary.toPlainText(), dialog.status.text()
        buttons["Compile and preview"].click()
        assert dialog.approval is None
        buttons["Authorize baseline checks"].click()
        settled()
        assert "unavailable on baseline" in dialog.verification_summary.toPlainText()
        assert "FAIL against original bytes" in dialog.verification_summary.toPlainText()
        if os.environ.get("AF05_VERIFY_REAL"):
            assert "exact isolated collection PASS" in dialog.verification_summary.toPlainText()
        buttons["Approve catalog and seal"].click()
        settled()
        assert dialog.sealed_catalog and (dialog.sealed_catalog / "manifest.toml").is_file(), dialog.status.text()
        assert dialog.sealed_catalog.with_suffix(".approval.json").is_file()
        buttons["Compile and preview"].click()
        settled()
        assert dialog.approval and dialog.approval[1].digest == dialog.catalog_review.package, dialog.status.text()
        buttons["Approve and run"].click()
        settled()
        assert dialog.result and "SUCCESS" in dialog.report.toPlainText(), dialog.status.text()
        buttons["Accept result"].click()
        settled()
        assert "Operator decision: accept" in dialog.report.toPlainText()
        assert len(calls) == 5 and len(trace) == 2 and len(approvals) == 7
        state = dialog.workflow.live_state(dialog.session)
        assert state["tasks"][0][2] == "ACCEPTED" and state["frontier"] and state["attempt"]
        assert development.source_snapshot(source) == before
    finally:
        dialog.cancel()
        dialog.close()
        window.close()


def test_hybrid_architect_and_verified_escalation_share_budget(session_factory, tmp_path, monkeypatch):
    preflight, authorization, _, trace, _ = session_factory()
    source = Path(authorization.preview.source)
    review_settings = authorization.preview.settings.model_copy(update={"chain": ("fast",)})
    calls = []

    def reply(model, content, options):
        response = {"model": model, "choices": [{"message": {"role": "assistant", "content": content},
                                                "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 130, "completion_tokens": 47, "total_tokens": 177}}
        options["start"]("application/json")
        options["write"](json.dumps(response).encode())

    def cloud(host, port, path, body, *, authorization, **options):
        request = json.loads(body)
        assert host == "provider.invalid" and port == 443 and path.endswith("/chat/completions")
        assert authorization == "fixture-openai-credential" and authorization not in body.decode()
        calls.append(request["model"])
        if request["model"] == "fixture-plan":
            assert "README.md" in request["messages"][0]["content"]
            reply(request["model"], json.dumps({"architecture": "Reviewed component.",
                                               "instructions": ["Keep the reviewed gate contract."]}), options)
        else:
            assert "escalation" in request["messages"][0]["content"]
            reply(request["model"], "VALUE = 1\n", options)

    def local(_, model, _method, _path, body, **options):
        assert b"fixture-openai-credential" not in body
        calls.append(model)
        reply(model, "VALUE = -2\n", options)

    base = inference_fixture.build_policy()
    paid = tuple(model.model_copy(update={"input_ceiling": 32_768}) for model in base.paid)
    policy = base.model_copy(update={"paid": paid, "budget": base.budget.model_copy(
        update={"micros": 100_000, "tokens": 120_000, "seconds": 900, "requests": 3})})
    session = inference_module.InferenceSession(policy, "fixture-openai-credential", send_cloud=cloud, send_local=local)
    cockpit = workflow.Workflow(tmp_path / "desktop")
    monkeypatch.setattr(cockpit.settings, "load", lambda: SimpleNamespace(settings=review_settings))
    monkeypatch.setattr(workflow, "DockerBackend", runner.DockerBackend)
    real_preview = workflow.make_preview
    monkeypatch.setattr(workflow, "make_preview", lambda *args, **kwargs: real_preview(
        *args, **kwargs, identify=lambda _, model: next(w.identity for w in authorization.preview.workers
                                                      if w.identity.model == model)))
    architect = cockpit.architect_preview(source, preflight.package, "README.md", (),
                                          "Develop and verify the component", "", session)
    with pytest.raises(ValueError, match="exact, current"):
        cockpit.generate_proposal(architect, "0" * 64, preflight.package, session, Event())
    assert not calls
    generated = cockpit.generate_proposal(architect, settings.fingerprint(architect), preflight.package, session, Event())
    with pytest.raises(ValueError, match="consumed"):
        cockpit.generate_proposal(architect, settings.fingerprint(architect), preflight.package, session, Event())
    package = workflow.compile_proposal(source, generated, preflight.package)
    preview = cockpit.preview(source, package, executor="opencode", native_image=None, attempts=(1, 1),
                               seconds=900, attempt_seconds=120, inference=session)
    assert preview.inference_ledger == architect.ledger
    lines = []
    outcome, result, report, patch, _, operator = cockpit.run(
        preview, package, settings.fingerprint(preview), Event(), lines.append, session)
    assert outcome.outcome == "SUCCESS", (outcome, lines, report)
    assert calls == ["fixture-plan", "fast", "fixture-code"]
    assert [row[1]["mode"] for row in trace] == ["initial", "escalation"]
    assert "+VALUE = 1" in patch
    decision = workflow.Disposition(session=preview.id, result=result, reviewer=operator, decision="accept")
    cockpit.decide(decision, settings.fingerprint(decision))
    assert cockpit.inspect(preview.id)[4] == decision
    ledger = session.ledger.summary()
    assert [row["role"] for row in ledger["requests"]] == ["architect", "implementation", "escalation"]
    assert all(row["input_tokens"] == 130 for row in ledger["requests"])
    assert "fixture-openai-credential" not in report + preview.model_dump_json()
    persisted = json.loads((cockpit.base / f"planning-{architect.ledger}.json").read_bytes())
    assert persisted["requests"] == ledger["requests"]


def test_cloud_only_preview_never_selects_a_local_model(session_factory):
    preflight, authorization, package, _, _ = session_factory()
    example = inference_fixture.build_policy()
    cloud = inference_module.InferencePolicy(
        mode="CLOUD", endpoint=example.endpoint, budget=example.budget,
        paid=(example.paid[0], example.paid[1].model_copy(update={"role": "implementation"}),
              example.paid[1].model_copy(update={"role": "repair", "model": "fixture-repair"})),
    )
    controlled = inference_module.InferenceSession(cloud, "fixture-credential")
    old = authorization.preview
    backend = runner.DockerBackend(Path(old.settings.docker.path), preflight.base)

    def reject_local(*_):
        pytest.fail("Cloud-only workflow tried to select a local worker")

    preview = development.make_preview(Path(old.source), package, old.settings, backend, max_seconds=300,
                                       identify=reject_local, attempts=(1, 2), inference=controlled)
    assert [(row.profile_model, row.attempts) for row in preview.workers] == [
        ("cloud/implementation", 1), ("cloud/repair", 2),
    ]


def test_metered_retry_preserves_verified_predecessor(session_factory, tmp_path, monkeypatch):
    _, authorization, package, trace, responses = session_factory(tasks=2)
    source = Path(authorization.preview.source)
    cockpit = workflow.Workflow(tmp_path / "desktop")
    monkeypatch.setattr(cockpit.settings, "load", lambda: SimpleNamespace(settings=authorization.preview.settings))
    monkeypatch.setattr(workflow, "DockerBackend", runner.DockerBackend)
    real_preview = workflow.make_preview
    monkeypatch.setattr(workflow, "make_preview", lambda *args, **kwargs: real_preview(
        *args, **kwargs, identify=lambda _, model: next(w.identity for w in authorization.preview.workers
                                                      if w.identity.model == model)))
    policy = inference_module.InferencePolicy(mode="LOCAL", budget=inference_module.SpendLimit(
        micros=0, tokens=120000, requests=10, seconds=1200))

    def local(_, model, _method, _path, body, *, start, write, **kwargs):
        start("application/json")
        write(json.dumps({"model": model, "choices": [{"message": {"role": "assistant", "content": "fixture"},
                                                      "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": 130, "completion_tokens": 47}}).encode())

    inference = inference_module.InferenceSession(policy, None, send_local=local)
    responses.extend([b"VALUE = 1\n", _settled_pipe_error(), b"VALUE = 2\n"])
    preview = cockpit.preview(source, package, executor="opencode", native_image=None, attempts=(1, 1),
                               seconds=1200, attempt_seconds=120, inference=inference)
    outcome, result, *_ = cockpit.run(preview, package, settings.fingerprint(preview), Event(), lambda _: None,
                                      inference)
    assert outcome.outcome == "BLOCKED" and result is None and len(trace) == 2, outcome
    files = development.SessionFiles(cockpit.base, preview.id)
    before = runtime.RuntimeStore(files.root / "runtime.sqlite").view().tasks["T01"].acceptance
    assert before
    approval = cockpit.recovery_preview(preview.id, "retry", inference)
    with pytest.raises(ValueError, match="exact recovery"):
        cockpit.recover(approval, "0" * 64, Event(), lambda _: None, inference)
    progress, result, *_ = cockpit.recover(approval, settings.fingerprint(approval), Event(), lambda _: None, inference)
    assert progress.outcome == "SUCCESS" and result and len(trace) == 3, progress
    assert runtime.RuntimeStore(files.root / "runtime.sqlite").view().tasks["T01"].acceptance == before


def test_qt_deepseek_workflow_requires_distinct_approvals(session_factory, tmp_path, monkeypatch):
    widgets = pytest.importorskip("PySide6.QtWidgets")
    desktop = import_module("agentforge.desktop")
    dialogs = import_module("agentforge.workflow_dialog")
    application = widgets.QApplication.instance() or widgets.QApplication(["AgentForge", "-platform", "offscreen"])
    preflight, authorization, _, trace, responses = session_factory()
    source = Path(authorization.preview.source)
    window = desktop.Desktop(source, None, local_state=tmp_path / "desktop")
    window.open_workflow()
    dialog = window.workflow_dialog
    proposal = workflow.seed_proposal(source, preflight.package, "README.md")
    calls = []

    def cloud(host, port, path, body, *, authorization, start, write, **_):
        request = json.loads(body)
        assert (host, port, path) == ("api.deepseek.com", 443, "/chat/completions")
        assert authorization == "fixture-openai-credential" and authorization not in body.decode()
        assert request["model"] == "deepseek-flash" and request["thinking"] == {"type": "disabled"}
        calls.append(request["model"])
        text = {1: "Confirm the required behavior in the catalog.",
                2: json.dumps({"architecture": "Reviewed component.", "instructions": ["Implement the task."],
                               "reads": ["unauthorized.py"]}),
                3: json.dumps({"architecture": "Reviewed component.", "instructions": ["Implement the task."]}),
                }.get(len(calls), "VALUE = 1\n")
        start("application/json")
        write(json.dumps({"model": "deepseek-flash", "choices": [{"message": {"role": "assistant", "content": text},
                                                                 "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": 130, "completion_tokens": 47}}).encode())

    def settled():
        deadline = time.monotonic() + 120
        while dialog.active is not None and time.monotonic() < deadline:
            application.processEvents()
            time.sleep(.01)
        assert dialog.active is None

    monkeypatch.setattr(dialogs, "InferenceSession",
                        lambda policy, key: inference_module.InferenceSession(policy, key, send_cloud=cloud))
    monkeypatch.setattr(dialog.workflow.settings, "load", lambda: SimpleNamespace(settings=authorization.preview.settings))
    monkeypatch.setattr(workflow, "DockerBackend", runner.DockerBackend)
    buttons = {button.text(): button for button in dialog.findChildren(widgets.QPushButton)}
    confirmed = []

    def approve(title, digest):
        confirmed.append((title, digest))
        return True

    monkeypatch.setattr(dialog, "confirm", approve)
    inspected = []
    monkeypatch.setattr(dialog, "show_text", lambda *content: inspected.append(content))
    try:
        dialog.source.setText(str(source))
        dialog.catalog.setText(str(preflight.package))
        dialog.spec.setCurrentText("README.md")
        dialog.question.setPlainText("Implement and verify the component.")
        dialog.profiles.mode.setCurrentText("CLOUD")
        dialog.profiles.money.setValue(1)
        dialog.profiles.requests.setValue(20)
        dialog.profiles.key.setText("fixture-openai-credential")
        buttons["Apply profiles and start budget"].click()
        buttons["Preview requirements discussion"].click()
        settled()
        assert dialog.architect_review and not calls, dialog.status.text()
        buttons["Approve and send"].click()
        settled()
        assert "required behavior" in dialog.architect_content.toPlainText()
        assert dialog.proposal is None
        buttons["Preview structured proposal"].click()
        settled()
        assert dialog.architect_review and len(calls) == 1, dialog.status.text()
        assert "Proposal schema" not in dialog.architect_content.toPlainText()
        buttons["Advanced request inspection"].click()
        assert "Proposal schema" in inspected[-1][1] and "README.md" in inspected[-1][1]
        buttons["Approve and send"].click()
        settled()
        assert dialog.proposal is None and "Immutable fields" in dialog.status.text()
        buttons["Preview structured proposal"].click()
        settled()
        buttons["Approve and send"].click()
        settled()
        assert dialog.tasks.topLevelItemCount() == 1 and len(calls) == 3, dialog.status.text()
        assert dialog.proposal.tasks[0].reads == proposal.tasks[0].reads
        assert dialog.proposal.tasks[0].writes == proposal.tasks[0].writes
        assert dialog.proposal.tasks[0].id == proposal.tasks[0].id
        buttons["Compile and preview"].click()
        settled()
        assert dialog.approval and "Verify" in dialog.preview_text.toPlainText(), dialog.status.text()
        assert "$1.000000" in dialog.preview_text.toPlainText() and len(calls) == 3
        observed = transport.AttachedResult(
            "ERROR", 3, process_state="COMPLETED", upstream_state="SETTLED", upstream_finished=10,
            stderr=b'AF05_BRIDGE {"event":"provider_event_limit"}\nAF03_PROVIDER_EXIT -9\n',
            failures=({"operation": "stdin.write_header", "errno": 22, "winerror": None,
                       "exception": "OSError", "message": "Invalid argument", "traceback": []},),
            pipe_cleanup={"stdin": "closed_with_error", "stdout": "closed", "stderr": "closed"},
            inference={"received": 10, "authorized": 10, "forwarded": 10, "completed": 9, "http_status": [200] * 10},
        )
        failure = import_module("agentforge.docker_backend").DockerWriterFailure("Controlled header failure", observed)
        responses.append(failure)
        buttons["Approve and run"].click()
        settled()
        assert "BLOCKED" in dialog.report.toPlainText(), dialog.status.text()
        assert dialog.session in dialog.workflow.sessions() and len(calls) == 13
        assert not dialog.accept_button.isEnabled()
        buttons["Retry / resume verified frontier"].click()
        settled()
        settled()
        assert dialog.result and "SUCCESS" in dialog.report.toPlainText(), dialog.status.text()
        assert "+VALUE = 1" in dialog.diff.toPlainText()
        assert "2478 reported tokens" in dialog.report.toPlainText()
        assert len(trace) == 2
        buttons["Accept result"].click()
        settled()
        assert "Operator decision: accept" in dialog.report.toPlainText(), dialog.status.text()
        assert len({digest for _, digest in confirmed}) == 6
        assert calls == ["deepseek-flash"] * 14
        assert not (source / "src/value.py").exists()
    finally:
        dialog.cancel()
        dialog.close()
        window.close()


def test_workflow_compiles_runs_reviews_and_preserves_source(session_factory, tmp_path, monkeypatch):
    preflight, authorization, catalog, trace, responses = session_factory()
    source = Path(authorization.preview.source)
    proposal = workflow.seed_proposal(source, preflight.package, "README.md")
    compiled = workflow.compile_proposal(source, proposal, preflight.package)
    assert workflow.compile_proposal(source, workflow.import_proposal(proposal.model_dump_json()), preflight.package).digest == compiled.digest
    assert compiled.inventory == catalog.inventory
    assert proposal.spec_digest.encode() in compiled.files["ARCHITECTURE.md"]
    change = proposal.tasks[0].model_copy(update={"writes": ("rogue.py",)})
    with pytest.raises(ValueError, match="write scopes"):
        workflow.compile_proposal(source, proposal.model_copy(update={"tasks": (change,)}), preflight.package)
    with pytest.raises(ValueError, match="milestone specification"):
        workflow.compile_proposal(source, proposal.model_copy(update={"spec_digest": "0" * 64}), preflight.package)

    cockpit = workflow.Workflow(tmp_path / "desktop")
    monkeypatch.setattr(cockpit.settings, "load", lambda: SimpleNamespace(settings=authorization.preview.settings))
    monkeypatch.setattr(workflow, "DockerBackend", runner.DockerBackend)
    real_preview = workflow.make_preview
    monkeypatch.setattr(workflow, "make_preview", lambda *args, **kwargs: real_preview(
        *args, **kwargs, identify=lambda _, model: next(w.identity for w in authorization.preview.workers
                                                      if w.identity.model == model)))
    preview = cockpit.preview(source, compiled, executor="opencode", native_image=None, attempts=(2, 1),
                               seconds=3600, attempt_seconds=120)
    with pytest.raises(ValueError, match="exact current preview"):
        cockpit.run(preview, compiled, "0" * 64, Event(), lambda _: None)
    responses.append(b"VALUE = 1\n")
    lines = []
    outcome, result, report, patch, verdict, operator = cockpit.run(
        preview, compiled, settings.fingerprint(preview), Event(), lines.append)
    assert outcome.outcome == "SUCCESS" and result and not verdict and len(trace) == 1
    assert "Final gate bytes" in "\n".join(lines)
    assert "PASS" in report and "+VALUE = 1" in patch
    decision = workflow.Disposition(session=preview.id, result=result, reviewer=operator, decision="accept")
    with pytest.raises(ValueError, match="exact result"):
        cockpit.decide(decision, "0" * 64)
    cockpit.decide(decision, settings.fingerprint(decision))
    assert cockpit.inspect(preview.id)[4] == decision
    with pytest.raises(ValueError, match="current verified result"):
        cockpit.decide(decision.model_copy(update={"decision": "reject"}), settings.fingerprint(
            decision.model_copy(update={"decision": "reject"})))
    assert development.source_snapshot(source).head == authorization.preview.baseline
    assert not (source / "src").exists()
    (cockpit.base / preview.id[:16] / "result.patch").write_bytes(b"forged")
    with pytest.raises(ValueError, match="Published result or patch"):
        cockpit.inspect(preview.id)


def test_spec_kit_inputs_are_plain_bounded_documents(tmp_path):
    for name in ("spec.md", "plan.md", "tasks.md"):
        (tmp_path / name).write_text(f"Review {name}", encoding="utf-8")
    assert "## tasks.md\nReview tasks.md" in workflow.spec_kit_artifacts(tmp_path)
    (tmp_path / "plan.md").write_bytes(b"a" * 16_385)
    with pytest.raises(ValueError, match="safe read boundary"):
        workflow.spec_kit_artifacts(tmp_path)


@pytest.mark.parametrize("session_factory", [True], indirect=True)
def test_attributed_session_preserves_source_candidate_and_result(session_factory):
    def read_powershell(_, __, inventory):
        inventory["tasks"]["T01"]["reads"].append("check.ps1")

    files, authorization, package, trace, responses = session_factory(mutate=read_powershell)
    responses.append(b"VALUE = 1\n")
    source = Path(authorization.preview.source)
    original = development.source_snapshot(source, package)
    assert original.files[".gitattributes"] == PILOT_ATTRIBUTES
    assert original.files["check.ps1"] == POWERSHELL_BLOB
    assert (source / "check.ps1").read_bytes() == POWERSHELL_BLOB.replace(b"\n", b"\r\n")

    outcome = runner.execute_session(files, emit=lambda _: None)
    assert outcome.outcome == "SUCCESS", outcome
    assert all(".gitattributes" not in projection for _, _, _, projection in trace)
    assert trace[0][3]["check.ps1"] == POWERSHELL_BLOB
    _, _, progress = files.reopen()
    root = files.root / "repo"
    manager = worktrees.Worktrees(files.root / "trees", prepare=False)
    assert manager._tree_entries(root, progress.staged_source) == manager._tree_entries(source, original.head)
    assert (root / "check.ps1").read_bytes() == POWERSHELL_BLOB
    scheduler, _ = runner._prepare(files, authorization, package, progress, original)
    result = session_results.verify_published(files, scheduler, progress)
    assert manager._tree_entries(root, result.commit) == manager._tree_entries(root, result.attempted)
    assert manager._git(root, "show", f"{result.commit}:src/mod1.py").stdout == b"VALUE = 1\n"
    for path in (".gitattributes", "check.ps1"):
        assert manager._git(root, "show", f"{result.commit}:{path}").stdout == original.files[path]
    patch = (files.root / "result.patch").read_bytes()
    assert hashlib.sha256(patch).hexdigest() == result.patch
    assert b"+VALUE = 1\n" in patch and b"diff --git a/.gitattributes" not in patch and b"check.ps1" not in patch
    owned = manager.create(root, progress.preparation, start=result.attempted)
    assert (Path(owned.root) / "check.ps1").read_bytes() == POWERSHELL_BLOB.replace(b"\n", b"\r\n")
    candidate = runtime.Candidate(sha=result.attempted, baseline_sha=progress.preparation, plan_revision=1)
    manager.observe(owned, candidate, ("src/mod1.py",))
    assert manager.verifier_input(owned, candidate, ("check.ps1",), ()) == {"check.ps1": POWERSHELL_BLOB}
    (Path(owned.root) / ".gitattributes").write_bytes(b"* text=auto\n")
    with pytest.raises(ValueError, match="Protected candidate path"):
        manager.checkpoint(owned, (".gitattributes",), "Attempt to edit attribute policy")
    assert development.source_snapshot(source, package) == original
    assert (source / "check.ps1").read_bytes() == POWERSHELL_BLOB.replace(b"\n", b"\r\n")


@pytest.mark.parametrize(("path", "data", "reason"), [
    (".gitattributes", b"* filter=program\n", "Unsupported tracked"),
    (".gitattributes", b"* diff=program\n", "Unsupported tracked"),
    (".gitattributes", b"* merge=program\n", "Unsupported tracked"),
    (".gitattributes", b"* working-tree-encoding=UTF-16\n", "Unsupported tracked"),
    (".gitattributes", b"* ident\n", "Unsupported tracked"),
    (".gitattributes", b"*.py text eol=crlf\n", "Unsupported tracked"),
    (".gitattributes", b"* text=auto\n* text=auto\n", "Unsupported tracked"),
    ("sub/.gitattributes", b"* text=auto\n", "exact root"),
    (".GITATTRIBUTES", b"* text=auto\n", "exact root"),
])
def test_source_rejects_unreviewed_attribute_rules(tmp_path, path, data, reason):
    root = tmp_path / "source"
    root.mkdir()
    (tmp_path / "trees").mkdir()
    manager = worktrees.Worktrees(tmp_path / "trees")
    manager._git(root, "init", "--template=")
    target = root / path
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(data)
    blob = manager._git(root, "hash-object", "-w", "--no-filters", "--stdin", input_data=data).stdout.decode().strip()
    manager._git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
    manager._git(root, "commit", "-m", "Unreviewed source rules")
    with pytest.raises(ValueError, match=reason):
        development.source_snapshot(root)


@pytest.mark.parametrize("case", ["info", "include", "local-filter", "ignored", "global"])
def test_source_does_not_inherit_extra_git_attributes(tmp_path, monkeypatch, case):
    root = tmp_path / "source"
    root.mkdir()
    (tmp_path / "trees").mkdir()
    manager = worktrees.Worktrees(tmp_path / "trees")
    manager._git(root, "init", "--template=")
    runner._write_tree(root, {".gitignore": b"sub/.gitattributes\n", ".gitattributes": PILOT_ATTRIBUTES,
                              "sub/kept.py": b"VALUE = 1\n"})
    manager._git(root, "add", "--", ".")
    manager._git(root, "commit", "-m", "Isolated source rules")
    extra = tmp_path / "attributes"
    extra.write_bytes(b"* filter=external-program\n")
    if case == "include":
        manager._git(root, "config", "--local", "include.path", str(extra))
    if case == "local-filter":
        manager._git(root, "config", "--local", "filter.external-program.process", "should-never-run")
    if case == "info":
        (root / ".git" / "info").mkdir(exist_ok=True)
        (root / ".git" / "info" / "attributes").write_bytes(extra.read_bytes())
    if case == "ignored":
        (root / "sub" / ".gitattributes").write_bytes(extra.read_bytes())
    if case == "global":
        config = tmp_path / ".gitconfig"
        manager._git(root, "config", "--file", str(config), "core.attributesFile", str(extra))
        default = tmp_path / ".config" / "git"
        default.mkdir(parents=True)
        (default / "attributes").write_bytes(extra.read_bytes())
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(default.parent))
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
        snapshot = development.source_snapshot(root)
        assert snapshot.files["sub/kept.py"] == b"VALUE = 1\n"
        check = manager._git(root, "check-attr", "filter", "--", "sub/kept.py")
        assert check.stdout.strip().endswith(b": unspecified")
    else:
        with pytest.raises(ValueError, match="info/attributes|Unsupported local Git|outside the approved tree"):
            development.source_snapshot(root)


def test_serial_runner_uses_exact_session_approval_and_authenticates_pass(session_factory):
    files, authorization, package, trace, responses = session_factory()
    responses.append(b"VALUE = 1\n")
    outcome = runner.execute_session(files, emit=lambda _: None)
    assert outcome.outcome == "SUCCESS", outcome
    store = runtime.RuntimeStore(files.root / "runtime.sqlite")
    accepted = store.view().tasks["T01"].acceptance
    assert accepted.decision.source == "machine-verification"
    assert accepted.decision.parent_authorization == settings.fingerprint(authorization)
    assert len(trace) == 1 and trace[0][0] == "fast"
    assert {row["source"] for row in trace[0][1]["context"]} >= {
        "af-package/ARCHITECTURE.md", "af-package/ACCEPTANCE.md", "af-package/tasks/T01.md",
    }
    assert development.source_snapshot(Path(authorization.preview.source), package).tree == authorization.preview.source_tree


def test_autonomous_repair_escalation_and_verified_predecessor(session_factory):
    files, authorization, _, trace, responses = session_factory(tasks=2)
    responses.extend((b"VALUE = 1\n", b"VALUE = -2\n", b"VALUE = -3\n", b"VALUE = 2\n"))
    outcome = runner.execute_session(files, emit=lambda _: None)
    assert outcome.outcome == "SUCCESS", outcome
    assert [row[0] for row in trace] == ["fast", "fast", "fast", "strong"]
    assert [row[1]["mode"] for row in trace] == ["initial", "initial", "repair", "escalation"]
    assert trace[1][3] == {"src/mod1.py": b"VALUE = 1\n"}
    assert trace[2][3]["src/mod2.py"] == b"VALUE = -2\n"
    assert trace[3][3]["src/mod2.py"] == b"VALUE = -3\n"
    assert any("FAIL" in row["text"] for row in trace[3][1]["context"] if row["source"].startswith("gate:"))
    view = runtime.RuntimeStore(files.root / "runtime.sqlite").view()
    assert view.is_accepted("T01") and view.is_accepted("T02")
    assert view.tasks["T02"].execution.dependencies["T01"].candidate == view.tasks["T01"].candidate
    assert len(list(files.root.glob("a-*.json"))) == 4
    assert view.tasks["T02"].acceptance.decision.parent_authorization == settings.fingerprint(authorization)


def test_restart_reuses_exact_unconsumed_prepared_attempt(session_factory, monkeypatch):
    files, authorization, _, trace, responses = session_factory()
    run = runner.Scheduler.run

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(runner.Scheduler, "run", interrupt)
    assert runner.execute_session(files, emit=lambda _: None).outcome == "INTERRUPTED"
    grants = set(files.root.glob("a-*.json"))
    assert len(grants) == 1 and not trace
    saved = files.read(next(iter(grants)).name, runner.AttemptGrant)
    assert saved.session == settings.fingerprint(authorization)
    monkeypatch.setattr(runner.Scheduler, "run", run)
    responses.append(b"VALUE = 1\n")
    assert runner.execute_session(files, emit=lambda _: None, resume=True).outcome == "SUCCESS"
    assert set(files.root.glob("a-*.json")) == grants and len(trace) == 1


def test_cancel_before_preparation_never_launches_worker(session_factory):
    files, _, _, trace, _ = session_factory()
    (files.root / "cancel").touch()
    assert runner.execute_session(files, emit=lambda _: None).outcome == "CANCELLED"
    assert not trace and not (files.root / "repo").exists()


def test_final_gate_failure_retains_frontier_without_result_branch(session_factory):
    def reject_final(files, plan, inventory):
        inventory["final"] = [{"id": "final", "kind": "file", "path": "src/mod1.py", "text": "wrong\n"}]

    files, _, _, _, responses = session_factory(mutate=reject_final)
    responses.append(b"VALUE = 1\n")
    outcome = runner.execute_session(files, emit=lambda _: None)
    assert outcome.outcome == "BLOCKED" and "Final gate final reported FAIL" in outcome.reason
    assert outcome.result is None and not (files.root / "result.patch").exists()
    view = runtime.RuntimeStore(files.root / "runtime.sqlite").view()
    assert view.is_accepted("T01")
    assert json.loads((files.root / "report.json").read_bytes())["final_gates"][0]["outcome"] == "FAIL"


def test_partial_result_contains_only_verified_frontier(session_factory):
    files, authorization, _, trace, responses = session_factory(tasks=2, attempts=(1, 1))
    responses.extend((b"VALUE = 1\n", b"VALUE = -2\n", b"VALUE = -3\n"))
    outcome = runner.execute_session(files, emit=lambda _: None)
    assert outcome.outcome == "PARTIAL_SUCCESS", outcome
    result = import_module("agentforge.session_results")
    published = files.read("partial.json", result.PublishedResult)
    assert published.partial and published.branch.startswith("af-result/partial-")
    patch = (files.root / "partial.patch").read_bytes()
    assert b"+VALUE = 1" in patch and b"mod2.py" not in patch
    assert not (Path(authorization.preview.source) / "src").exists()
    assert len(trace) == 3


@pytest.mark.parametrize("session_factory", [False, True], ids=("plain", "attributed"), indirect=True)
def test_realistic_five_task_autonomous_acceptance(session_factory):
    files, authorization, package, trace, responses = session_factory(realistic=True)
    records, validation, metrics, report, api = MODULES.values()
    responses.extend((records, b"def make_record(name, count):\n    return name\n",
                      b"def make_record(name, count):\n    raise ValueError('invalid')\n",
                      validation, metrics, report, api))
    progress_messages = []
    outcome = runner.execute_session(files, emit=progress_messages.append)
    assert outcome.outcome == "SUCCESS", outcome
    expected = ["fast", "fast", "fast", "strong", "fast", "fast", "fast"]
    assert [row[0] for row in trace] == expected
    assert [row[1]["mode"] for row in trace] == ["initial", "initial", "repair", "escalation",
                                               "initial", "initial", "initial"]
    assert trace[4][3]["src/validation.py"] == validation and trace[-1][3]["src/report.py"] == report
    assert all(not name.startswith(("verification/", "af-package/")) for row in trace for name in row[3])
    assert all(files.read(path.name, runner.AttemptGrant).session == settings.fingerprint(authorization)
               for path in files.root.glob("a-*.json"))
    assert len(list(files.root.glob("a-*.json"))) == 7
    state = runtime.RuntimeStore(files.root / "runtime.sqlite").view()
    assert tuple(state.accepted_dependencies()) == package.order
    assert all(row.acceptance.decision.source == "machine-verification" for row in state.tasks.values())
    report_data = json.loads((files.root / "report.json").read_bytes())
    assert [row["outcome"] for row in report_data["final_gates"]] == ["PASS", "PASS"]
    assert report_data["results"][0]["application_paths"] == sorted(MODULES)
    result = report_data["results"][0]
    source = Path(authorization.preview.source)
    assert list(source.glob("src/*")) == [] and list(source.glob("verification/*")) == []
    assert development.source_snapshot(source, package).tree == authorization.preview.source_tree
    manager = worktrees.Worktrees(files.root / "trees", prepare=False)
    repo = files.root / "repo"
    assert manager._git(repo, "rev-parse", result["branch"] + "^").stdout.decode().strip() == outcome.preparation
    assert all(manager._git(repo, "cat-file", "blob", f"{result['commit']}:{name}").stdout == data
               for name, data in MODULES.items())
    assert b"return name\n" not in (files.root / "result.patch").read_bytes()
    assert runner.execute_session(files, resume=True, emit=lambda _: None) == outcome
    assert len(trace) == 7
    if destination := os.environ.get("AF05_EVIDENCE_OUT"):
        evidence = {"verifier": "Docker Desktop isolated pytest and Ruff" if os.environ.get("AF05_VERIFY_REAL")
                    else "controlled verifier observations", "attempts": expected,
                    "messages": progress_messages, "verified_tree": result["tree"], "result_commit": result["commit"],
                    "application_paths": result["application_paths"], "final_gates": report_data["final_gates"],
                    "source_unchanged": True, "outcome": outcome.outcome}
        Path(destination).write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")


@pytest.mark.parametrize("scenario", ["budget", "model"])
def test_budget_or_unapproved_model_does_not_start_worker(session_factory, monkeypatch, scenario):
    files, _, _, trace, _ = session_factory(max_seconds=60 if scenario == "budget" else 3600)
    if scenario == "model":
        def replaced(endpoint, name):
            return development.LocalIdentity(endpoint=endpoint, version="fixture", model=name,
                                             digest="f" * 64, size=1, context_length=8192)
        monkeypatch.setattr(adapter, "observe_identity", replaced)
    outcome = runner.execute_session(files, cancel=Event(), emit=lambda _: None)
    assert outcome.outcome == ("BUDGET_EXHAUSTED" if scenario == "budget" else "BLOCKED")
    assert not trace


@pytest.mark.parametrize("scenario", ["scope", "false-success", "provider", "timeout"])
def test_failed_observation_does_not_publish_candidate(session_factory, scenario):
    files, _, _, trace, responses = session_factory(attempts=(1, 1))
    backend = import_module("agentforge.docker_backend")
    responses.extend({
        "scope": [{"verification/test_unapproved.py": b"pass\n"}],
        "false-success": [{}, {}],
        "provider": [backend.DockerWriterFailure("unavailable", transport.AttachedResult(
            "EXITED", 1, process_state="COMPLETED", inference={"completed": 0},
        ))],
        "timeout": [backend.DockerWriterFailure("timeout", engine.ProcessResult("TIMEOUT", process_state="COMPLETED"))],
    }[scenario])
    outcome = runner.execute_session(files, emit=lambda _: None)
    assert outcome.outcome == "BLOCKED" and not outcome.result
    view = runtime.RuntimeStore(files.root / "runtime.sqlite").view()
    assert not view.is_accepted("T01") and len(trace) == (2 if scenario == "false-success" else 1)
    if scenario != "false-success":
        assert view.tasks["T01"].repairs == 0


def test_changed_package_and_concurrent_runner_fail_before_launch(session_factory):
    files, _, _, trace, _ = session_factory()
    with files.lock(), pytest.raises(ValueError, match="Another frontend"):
        runner.execute_session(files, emit=lambda _: None)
    (files.package / "tasks/T01.md").write_bytes(b"Changed document")
    with pytest.raises(ValueError, match="SHA-256"):
        runner.execute_session(files, emit=lambda _: None)
    assert not trace


def test_changed_original_baseline_stops_without_a_worker(session_factory):
    files, authorization, _, trace, _ = session_factory()
    source = Path(authorization.preview.source)
    (source / "README.md").write_bytes(b"# changed\n")
    outcome = runner.execute_session(files, emit=lambda _: None)
    assert outcome.outcome == "BLOCKED" and "baseline" in outcome.reason and not trace


def test_resume_authenticates_existing_evidence_before_reporting_success(session_factory):
    files, _, _, _, responses = session_factory()
    responses.append(b"VALUE = 1\n")
    assert runner.execute_session(files, emit=lambda _: None).outcome == "SUCCESS"
    first = next((files.root / "evidence").glob("*/manifest"))
    first.write_bytes(first.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="authentication"):
        runner.execute_session(files, resume=True, emit=lambda _: None)


def test_cli_requires_one_exact_confirmation_then_reports_result(session_factory, monkeypatch, capsys):
    files, authorization, _, trace, responses = session_factory()
    cli = import_module("agentforge.cli")
    preview = authorization.preview.model_copy(update={"id": uuid4().hex})
    saved = settings.SettingsRecord(settings=preview.settings, digest=preview.settings_digest,
                                    decision=authorization.decision)
    monkeypatch.setattr(session_cli.SettingsStore, "load", lambda _: saved)
    monkeypatch.setattr(session_cli, "make_preview", lambda *args, **kwargs: preview)
    prompts = []
    monkeypatch.setattr(session_cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda question: prompts.append(question) or settings.fingerprint(preview))
    responses.append(b"VALUE = 1\n")
    assert cli.main(["package", "validate", str(files.package)]) == 0
    assert cli.main(["run", "--repo", preview.source, "--package", str(files.package),
                     "--state", str(files.base), "--unattended"]) == 0
    assert len(prompts) == len(trace) == 1
    assert cli.main(["session", "--state", str(files.base), "report", preview.id]) == 0
    output = capsys.readouterr().out
    assert "SUCCESS" in output and "Local branch af-result/" in output


def _settled_pipe_error():
    failure = {"operation": "stdin.close", "exception": "OSError", "errno": 22, "winerror": 6,
               "message": "Invalid argument", "traceback": ["local_transport.py:1 supervise"]}
    result = transport.AttachedResult(
        "ERROR", 0, process_state="COMPLETED", upstream_state="SETTLED", upstream_finished=1,
        failures=(failure,), pipe_cleanup={"stdin": "closed_with_error", "stdout": "closed", "stderr": "closed"},
        inference={"received": 1, "authorized": 1, "forwarded": 1, "completed": 1, "http_status": [200]},
    )
    return import_module("agentforge.docker_backend").DockerWriterFailure("Controlled host pipe close", result)


def test_settled_infrastructure_retry_survives_restart_without_replaying_verified_task(session_factory, monkeypatch):
    files, authorization, _, trace, responses = session_factory(
        tasks=2, attempts=(1, 1), infrastructure="retry-settled-once",
    )
    responses.extend([b"VALUE = 1\n", _settled_pipe_error(), b"VALUE = 2\n"])
    resume = runner.Scheduler.resume

    def interrupt_after_reserving(*args, **kwargs):
        resume(*args, **kwargs)
        raise KeyboardInterrupt()

    with monkeypatch.context() as patch:
        patch.setattr(runner.Scheduler, "resume", interrupt_after_reserving)
        assert runner.execute_session(files, emit=lambda _: None).outcome == "INTERRUPTED"
    assert [row[0] for row in trace] == ["fast", "fast"]
    db = runtime.RuntimeStore(files.root / "runtime.sqlite")
    accepted = db.view().tasks["T01"].acceptance
    retry = files.read("infra-retry.json", development.InfrastructureRetry)
    assert retry.session == settings.fingerprint(authorization)

    assert runner.execute_session(files, resume=True, emit=lambda _: None).outcome == "SUCCESS"
    assert runner.execute_session(files, resume=True, emit=lambda _: None).outcome == "SUCCESS"
    assert len(trace) == 3 and [row[0] for row in trace] == ["fast", "fast", "fast"]
    assert db.view().tasks["T01"].acceptance == accepted
    assert db.view().tasks["T02"].repairs == 0
    report = json.loads((files.root / "report.json").read_bytes())
    assert report["infrastructure_retry_reserved_for"] == retry.failed_run
    failure, success = report["tasks"][1]["attempts"]
    assert failure["id"] == retry.failed_run and failure["classification"] == "infrastructure" and not failure["gates"]
    assert failure["transport_evidence"]["transport_failures"][0]["errno"] == 22
    assert success["classification"] == "verification_passed" and success["id"] != failure["id"]


@pytest.mark.parametrize("policy", ["stop", "retry-settled-once"])
def test_settled_infrastructure_limit_preserves_verified_frontier(session_factory, policy):
    files, _, _, trace, responses = session_factory(tasks=2, infrastructure=policy)
    responses.extend([b"VALUE = 1\n", _settled_pipe_error(), _settled_pipe_error()])
    result = runner.execute_session(files, emit=lambda _: None)
    assert result.outcome == "PARTIAL_SUCCESS" and result.result == "partial.json"
    db = runtime.RuntimeStore(files.root / "runtime.sqlite")
    view = db.view()
    assert view.is_accepted("T01") and not view.is_accepted("T02") and view.tasks["T02"].repairs == 0
    assert (files.root / "infra-retry.json").exists() == (policy != "stop")
    assert len(trace) == (2 if policy == "stop" else 3)
    assert runner.execute_session(files, resume=True, emit=lambda _: None) == result
    assert len(trace) == (2 if policy == "stop" else 3)


def _provider_failure(*, compatible=True, settled=True, kind="bridge"):
    failure = {"message": "ECONNREFUSED: Unable to connect" if compatible else "Model unavailable",
               "code": "ECONNREFUSED" if compatible else "model_not_found",
               "data": {"baseURL": "https://example.test/private"}}
    event = b"AF03_EVENT " + base64.b64encode(json.dumps({"type": "error", "error": failure}).encode()) + b"\n"
    stderr = (event + b'AF05_BRIDGE {"event":"bridge_refused"}\n'
              b'AF05_BRIDGE {"event":"bridge_exited_early","exit":23}\nAF03_PROVIDER_EXIT 1\n')
    failures = ()
    status, forwarded, received = "EXITED", 4, 4
    if kind == "host":
        failures = ({"operation": "upstream.connect", "exception": "ConnectionRefusedError", "errno": 10061,
                     "winerror": 10061, "message": "Connection refused", "traceback": []},)
        stderr, status, forwarded, received = b"", "ERROR", 0, 1
    result = transport.AttachedResult(
        status, 1, stderr=stderr, process_state="COMPLETED" if settled else "UNCERTAIN",
        upstream_state="SETTLED" if settled else "UNCERTAIN", upstream_finished=forwarded,
        inference={"received": received, "authorized": received, "forwarded": forwarded, "completed": forwarded,
                   "http_status": [200] * forwarded},
        pipe_cleanup=dict.fromkeys(transport.PIPE_NAMES, "closed"), failures=failures,
    )
    return import_module("agentforge.docker_backend").DockerWriterFailure("Controlled connection error", result)


def test_provider_budget_is_separate_and_retry_keeps_exact_failed_candidate(session_factory, monkeypatch):
    files, authorization, _, trace, responses = session_factory(tasks=2, attempts=(1, 1), infrastructure="retry-provider")
    responses.extend([b"VALUE = 1\n", b"VALUE = -2\n", _provider_failure(), b"VALUE = 2\n"])
    resume = runner.Scheduler.resume

    def interrupt_after_reserving(*args, **kwargs):
        resume(*args, **kwargs)
        raise KeyboardInterrupt()

    with monkeypatch.context() as patch:
        patch.setattr(runner.Scheduler, "resume", interrupt_after_reserving)
        assert runner.execute_session(files, emit=lambda _: None).outcome == "INTERRUPTED"
    saved, = files.provider_retries().entries
    assert [row[0] for row in trace] == ["fast", "fast", "strong"]
    assert runner.execute_session(files, resume=True, emit=lambda _: None).outcome == "SUCCESS"
    assert files.provider_retries().entries == (saved,)
    assert [row[0] for row in trace] == ["fast", "fast", "strong", "strong"]
    assert trace[2][3] == trace[3][3]
    view = runtime.RuntimeStore(files.root / "runtime.sqlite").view()
    assert view.is_accepted("T01") and view.is_accepted("T02") and view.tasks["T02"].repairs == 1
    assert (saved.session, saved.task, saved.fault) == (
        settings.fingerprint(authorization), "T02", "local-bridge-unavailable",
    )
    report = json.loads((files.root / "report.json").read_bytes())
    infra = next(row for row in report["tasks"][1]["attempts"] if row["id"] == saved.failed_run)
    assert infra["classification"] == "infrastructure" and not infra["gates"]
    assert infra["provider_errors"][0]["code"] == "ECONNREFUSED"
    assert "ECONNREFUSED" in (files.root / "report.md").read_text(encoding="utf-8")
    assert "example.test" not in repr(report)
    assert runner.execute_session(files, resume=True, emit=lambda _: None).outcome == "SUCCESS" and len(trace) == 4


@pytest.mark.parametrize("mode", ["per-task", "per-session", "unsupported", "uncertain", "default"])
def test_provider_recovery_refuses_exhausted_or_unproven_attempt(session_factory, mode):
    tasks = 4 if mode == "per-session" else 2
    files, _, _, trace, responses = session_factory(tasks=tasks, infrastructure="stop" if mode == "default"
                                                   else "retry-provider")
    responses.append(b"VALUE = 1\n")
    if mode == "per-session":
        responses.extend((_provider_failure(kind="host"), b"VALUE = 2\n", _provider_failure(), b"VALUE = 3\n",
                          _provider_failure()))
    else:
        responses.extend((_provider_failure(compatible=mode != "unsupported", settled=mode != "uncertain"),
                          _provider_failure()))
    progress = runner.execute_session(files, emit=lambda _: None)
    entries = files.provider_retries().entries
    view = runtime.RuntimeStore(files.root / "runtime.sqlite").view()
    blocked = "T04" if mode == "per-session" else "T02"
    assert view.is_accepted("T01") and not view.is_accepted(blocked) and view.tasks[blocked].repairs == 0
    if mode == "uncertain":
        assert progress.outcome == "INTERRUPTED" and progress.result is None and not entries
    else:
        assert progress.outcome == "PARTIAL_SUCCESS" and progress.result == "partial.json"
        partial = (files.root / "partial.patch").read_bytes()
        assert b"VALUE = 1" in partial and f"VALUE = {tasks}".encode() not in partial
    assert len(entries) == {"per-task": 1, "per-session": 2}.get(mode, 0)
    assert len(trace) == {"per-task": 3, "per-session": 6}.get(mode, 2)
    if mode == "per-session":
        assert [entry.fault for entry in entries] == ["host-relay-refused", "local-bridge-unavailable"]
