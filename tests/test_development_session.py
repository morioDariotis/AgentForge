import base64
import json
import shutil
from importlib import import_module
from pathlib import Path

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


@pytest.fixture
def session_factory(tmp_path, monkeypatch):
    mock_docker = tmp_path / "docker.exe"
    mock_docker.write_bytes(b"fixture")
    tool = settings.Tool.inspect(str(mock_docker))
    git = settings.Tool.inspect(str(Path(shutil.which("git")).resolve(strict=True)))
    folders = [tmp_path / name for name in ("source", "git", "project-default", "controls", "sessions", "probe")]
    for folder in folders:
        folder.mkdir()
    root, git_state, projects, controls, sessions, probe = folders
    manager = worktrees.Worktrees(git_state)
    manager._git(root, "init", "-b", "fixture")
    (root / "README.md").write_bytes(b"# Controlled project\n")
    manager._git(root, "add", "--", "README.md")
    manager._git(root, "commit", "-m", "Fixture baseline")
    baseline = manager._git(root, "rev-parse", "HEAD").stdout.decode().strip()
    image = settings.CodingImage(id="sha256:" + "1" * 64, description="Fixture", opencode="2.4.3",
                                 binary_digest="2" * 64)
    reviewed = settings.DesktopSettings(
        operator="Fixture operator", projects=str(projects), controls=str(controls),
        git=git, docker=tool, ollama=None, ollama_version="fixture", coding=image, chain=("fast", "strong"),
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

        def run_workspace(self, run_id, selected, argv, *, identity, timeout, limit, cancel, persist, seed, progress):
            assert (self.state / (run_id + ".consumed")).is_file()
            material = json.loads(seed)
            prompt = json.loads(material["prompt"])
            payload = codec.decode(json.dumps(material["files"]).encode())
            trace.append((identity.model, prompt, tuple(material["writes"]), dict(payload)))
            for name in material["writes"]:
                payload[name] = responses.pop(0)
            assert "verification" not in repr(payload)
            event = base64.b64encode(b'{"type":"step_finish","part":{}}')
            observation = engine.ProcessResult("EXITED", 0, stderr=b"AF03_EVENT " + event, process_state="COMPLETED")
            return {"evidence": persist(observation, codec.encode(payload)), "resources_removed": True}

    monkeypatch.setattr(runner, "DockerBackend", ControlledDocker)

    def factory(tasks=1, **options):
        package_root = packages.write_package(tmp_path / "package", baseline=baseline, tasks=tasks,
                                              mutate=options.pop("mutate", None))
        package = packages.package.load_package(package_root)
        preview = development.make_preview(root, package, reviewed, ControlledDocker(mock_docker, probe),
                                           max_seconds=3600, identify=identify, **options)
        files = development.SessionFiles(sessions, preview.id)
        human = runtime.Review(reviewer=reviewed.operator, reference="exact-session-approval")
        authorization = files.authorize(preview, package, settings.fingerprint(preview), human)
        return files, authorization, package, trace, responses

    return factory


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
