"""Opt-in AF05 experiment through the actual native Docker worker and AF02 verifier."""

import json
import os
import shutil
import subprocess
from collections import Counter
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib import import_module
from pathlib import Path
from threading import Thread

import pytest

pytest.importorskip("pydantic")
development = import_module("agentforge.development_session")
settings = import_module("agentforge.workspace_settings")
runner = import_module("agentforge.session_runner")
runtime = import_module("agentforge.runtime")
adapter = import_module("agentforge.docker_adapter")
docker_backend = import_module("agentforge.docker_backend")
native_tools = import_module("agentforge.native_tools")
native_fixture = import_module("test_native_worker")
MODULES = import_module("test_development_session").MODULES
PACKAGE = Path(__file__).resolve().parents[1] / "examples/af05/report-pipeline"
LINT_PACKAGE = PACKAGE.with_name("report-pipeline-1.1")
VERIFIER = "sha256:004072c9e15efd7173f5fb7ca8318972ec52ae3bcc2a9d03ad65077a48a47bab"
OPENCODE = "sha256:f72ab21bdff3dec1976ff16d435f4da502b249a809567a7ea3905ce87c860c25"


def _source(root):
    def git(*args, env=None):
        return subprocess.check_output(("git", "-C", str(root), *args), env=env).decode().strip()

    git("init", "-b", "pilot", "--template=")
    (root / "README.md").write_bytes(b"# AgentForge AF05 sample source\n")
    git("-c", "core.autocrlf=false", "add", "--", "README.md")
    fixed_date = "2025-01-01T00:00:00+00:00"
    git("-c", "user.name=AgentForge Example", "-c", "user.email=example@agentforge.local", "-c", "commit.gpgsign=false",
        "commit", "-m", "AF05 example baseline",
        env={**os.environ, "GIT_AUTHOR_DATE": fixed_date, "GIT_COMMITTER_DATE": fixed_date})
    return git("rev-parse", "HEAD")


def test_lint_package_preserves_original_contracts_and_limits():
    original, aligned = (development.load_package(path) for path in (PACKAGE, LINT_PACKAGE))
    assert original.digest == "ea056bed6e90d14763ea8c3e3ac940a7dc222c884b88c94b77e204775aa1f339"
    assert (original.manifest.version, aligned.manifest.version) == ("1.0", "1.1")
    assert original.manifest.baseline == aligned.manifest.baseline
    assert original.order == aligned.order and original.inventory.final == aligned.inventory.final
    fixture = "verification/test_report_contract.py"
    assert original.files[fixture] == aligned.files[fixture]
    for old, new in zip(original.plan.tasks, aligned.plan.tasks, strict=True):
        assert old == new.model_copy(update={"gates": old.gates, "acceptance": old.acceptance})
        before, after = original.inventory.tasks[old.id], aligned.inventory.tasks[old.id]
        assert before.reads == after.reads and before.gates == after.gates[:1]
        lint, = after.gates[1:]
        assert (lint.id, lint.kind) == ("lint", "ruff")
        assert lint.inputs == lint.targets == tuple(old.scope)


@pytest.mark.skipif(not os.environ.get("AF05_NATIVE_IMAGE"), reason="requires the reviewed immutable native Docker image")
@pytest.mark.parametrize("case", ["original", "lint-aligned", "continuity"])
def test_native_five_task_autonomous_acceptance(tmp_path, monkeypatch, case):
    lint_aligned = case != "original"
    continuity = case == "continuity"
    image = os.environ["AF05_NATIVE_IMAGE"]
    source, projects, controls, sessions, probe = [tmp_path / name for name in (
        "AF05-report-source", "projects", "controls", "sessions", "probe",
    )]
    for folder in (source, projects, controls, sessions, probe):
        folder.mkdir()
    package = development.load_package(LINT_PACKAGE if lint_aligned else PACKAGE)
    baseline = _source(source)
    assert baseline == package.manifest.baseline == "da78fc0d4c5ae4c392470cc6a34fb3485c9cc603"
    docker = Path(shutil.which("docker")).resolve(strict=True)
    reviewed = settings.DesktopSettings(
        operator="Controlled native experiment", projects=str(projects), controls=str(controls),
        git=settings.Tool.inspect(str(Path(shutil.which("git")).resolve(strict=True))),
        docker=settings.Tool.inspect(str(docker)), ollama=None, ollama_version="fixture",
        coding=settings.CodingImage(id=OPENCODE, description="Reference OpenCode", opencode="2.4.3",
                                    binary_digest="a96b460eb050b92ae49ab6598d6652790870c8e211c325ad907f89ebd54ea184"),
        chain=("fixture-fast", "fixture-strong"),
        verifier=settings.VerifierImage(id=VERIFIER, python="3.12.16", pytest="9.2.0", ruff="0.17.6"),
    )
    starts = []
    calls = []
    problems = []
    attempts = Counter()
    request_index = Counter()
    compacted = []
    metrics_start = []

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            try:
                assert self.path == "/v1/chat/completions"
                count = int(self.headers["Content-Length"])
                assert 0 < count <= 16_384
                request = json.loads(self.rfile.read(count))
                assert request["stream"] is False and request["max_tokens"] == 1024
                assert [item["function"]["name"] for item in request["tools"]] == list(native_tools.SCHEMAS)
                model, messages = request["model"], request["messages"]
                assert model in reviewed.chain
                task = json.loads(messages[1]["content"])
                task_id = task["task"]
                target, = (row["path"] for row in task["workspace"] if row["write"])
                reads = [row["path"] for row in task["workspace"] if row["read"] and row["path"] != target]
                if len(messages) == 2:
                    starts.append((task_id, model))
                    attempts[task_id, model] += 1
                    if lint_aligned and task_id == "T02" and len(starts) in (3, 4):
                        gate = next(row for row in task["context"] if row["source"].startswith("gate:lint:"))
                        source_context = next(row for row in task["context"] if row["source"] == target)
                        previous_import = "Counter" if len(starts) == 3 else "deque"
                        assert "F401" in gate["text"] and f"from collections import {previous_import}" in source_context["text"]
                        assert not (files.root / "result.patch").exists()
                    if lint_aligned and task_id == "T03":
                        exists = next(item for item in task["workspace"] if item["path"] == target)["exists"]
                        followup = attempts[task_id, model] > 1 or model == "fixture-strong"
                        if continuity and followup:
                            assert exists and "Avoid repeating an unchanged read" in task["purpose"]
                            gate = next(row for row in task["context"] if row["source"].startswith("gate:lint:"))
                            excerpt = next(row for row in task["context"] if row["source"] == target)
                            assert "F401" in gate["text"] and "from collections import Counter" in excerpt["text"]
                            assert "# discarded-repair" not in excerpt["text"]
                            metrics_start.append((task["starting_candidate"], gate["source"]))
                            if model == "fixture-strong":
                                assert any("IMPLEMENTATION_FAILURE" in row["text"] for row in task["context"]
                                           if row["source"].startswith("attempt:"))
                        elif not continuity:
                            assert not exists
                        if not continuity and followup:
                            assert task["resource_feedback"]["reason"] == "output_limit"
                key = (task_id, model, attempts[task_id, model])
                index = request_index[key]
                request_index[key] += 1
                previous = []
                pending = []
                results = []
                for message in messages[2:]:
                    if message["role"] == "assistant":
                        assert not pending
                        previous = [row["id"] for row in message["tool_calls"]]
                        pending = previous.copy()
                        results = []
                    elif message["role"] == "tool":
                        assert pending.pop(0) == message["tool_call_id"]
                        results.append(message)
                    else:
                        assert not pending
                        compacted.append(key)
                assert not pending
                payload = MODULES[target].decode()
                if task_id == "T02" and model == "fixture-fast":
                    if lint_aligned:
                        unused = "Counter" if attempts[task_id, model] == 1 else "deque"
                        payload = f"from collections import {unused}\n\n" + payload
                    else:
                        payload = ("def make_record(name, count):\n    return name\n" if attempts[task_id, model] == 1
                                   else "def make_record(name, count):\n    raise ValueError('invalid')\n")
                long_repair = lint_aligned and key == ("T02", "fixture-fast", 2)
                limited = case == "lint-aligned" and task_id == "T03" and model == "fixture-fast" and index == 2
                repeating = continuity and key == ("T03", "fixture-fast", 2)
                if long_repair:
                    if index == 0:
                        name, args = "read_file", {"path": target}
                    elif index == 1:
                        comments = "# Validation repair fixture with long retained tool observations.\n" * 36
                        name, args = "write_file", {"path": target, "content": payload + "\n# edit 0\n" + comments}
                    elif index in (3, 5, 7):
                        edit = (index - 3) // 2
                        name, args = "replace_text", {"path": target, "old": f"# edit {edit}", "new": f"# edit {edit + 1}"}
                    elif index < 10:
                        name, args = "read_file", {"path": target, "start_line": 1 + index % 3}
                    else:
                        name, args = "finish", {}
                elif index == 0:
                    name, args = ("read_file", {"path": reads[0]}) if reads else ("list_files", {})
                elif index == 1:
                    if reads:
                        assert json.loads(results[0]["content"])["text"] == MODULES[reads[0]].decode()
                    if task_id == "T03":
                        payload = payload.replace("return counts", "return counts  # refine")
                    if continuity and key == ("T03", "fixture-fast", 1):
                        payload = "from collections import Counter\n\n" + payload
                    if repeating:
                        payload += "\n# discarded-repair\n"
                    name, args = "write_file", {"path": target, "content": payload}
                elif repeating:
                    name, args = "read_file", {"path": target}
                elif index == 2 and task_id == "T03":
                    name, args = "replace_text", {"path": target, "old": "return counts  # refine", "new": "return counts"}
                else:
                    name, args = "finish", {}
                if limited:
                    tool_response = json.loads(native_fixture.answer(index + 1, model=model))
                    tool_response["choices"][0]["finish_reason"] = "length"
                else:
                    calls.append((task_id, model, name))
                    tool_response = native_fixture.ollama_answer(index + 1, name, args, model=model)
                if index == 0 and task_id in ("T03", "T05"):
                    tool_response["choices"][0]["message"]["tool_calls"].append({
                        "id": "second", "index": 1, "type": "function",
                        "function": {"name": "list_files", "arguments": {}},
                    })
                if index == 1:
                    tool_response["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = args
                output = json.dumps(tool_response).encode()
            except (AssertionError, KeyError, StopIteration, ValueError, TypeError) as exc:
                problems.append(type(exc).__name__)
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(output)))
            self.end_headers()
            self.wfile.write(output)

    with HTTPServer(("127.0.0.1", 0), Fixture) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}"

        def identity(observed, model):
            assert observed == endpoint and model in reviewed.chain
            return development.LocalIdentity(endpoint=endpoint, version="fixture", model=model,
                                             digest=("d" if model == "fixture-fast" else "e") * 64,
                                             size=1, context_length=16_384)

        monkeypatch.setattr(development, "LOCAL_RELAY", endpoint)
        monkeypatch.setattr(runner, "LOCAL_RELAY", endpoint)
        monkeypatch.setattr(adapter, "observe_identity", identity)
        monkeypatch.setattr(docker_backend, "observe_identity", identity)
        owner = Thread(target=server.serve_forever, daemon=True)
        owner.start()
        try:
            preview = development.make_preview(source, package, reviewed, docker_backend.DockerBackend(docker, probe),
                                               max_seconds=7200, attempt_seconds=180, executor="native",
                                               native_image=image, identify=identity)
            files = development.SessionFiles(sessions, preview.id)
            authorization = files.authorize(preview, package, settings.fingerprint(preview),
                                            runtime.Review(reviewer=reviewed.operator, reference="synthetic-native"))
            messages = []
            result = runner.execute_session(files, emit=messages.append)
            assert result.outcome == "SUCCESS", (result, problems, starts, calls, messages)
            assert runner.execute_session(files, resume=True, emit=messages.append) == result
        finally:
            server.shutdown()
            owner.join(timeout=5)
    assert not problems
    expected_starts = [("T01", "fixture-fast"), ("T02", "fixture-fast"), ("T02", "fixture-fast"),
                       ("T02", "fixture-strong"), ("T03", "fixture-fast")]
    if lint_aligned:
        expected_starts += [("T03", "fixture-fast"), ("T03", "fixture-strong")]
    assert starts == [*expected_starts, ("T04", "fixture-fast"), ("T05", "fixture-fast")]
    assert ("T03", "fixture-strong" if lint_aligned else "fixture-fast", "replace_text") in calls
    assert len(calls) == {"original": 22, "lint-aligned": 34, "continuity": 39}[case]
    view = runtime.RuntimeStore(files.root / "runtime.sqlite").view()
    assert tuple(view.accepted_dependencies()) == package.order
    assert all(state.acceptance.decision.parent_authorization == settings.fingerprint(authorization)
               for state in view.tasks.values())
    report = json.loads((files.root / "report.json").read_bytes())
    assert report["executor"] == "native" and report["coding_image"] == image
    assert [gate["outcome"] for gate in report["final_gates"]] == ["PASS", "PASS"]
    attempts_report = [attempt for task in report["tasks"] for attempt in task["attempts"]]
    assert [row["classification"] for row in attempts_report[:4]] == [
        "verification_passed", "candidate_failure", "candidate_failure", "verification_passed",
    ]
    if lint_aligned:
        for attempt in attempts_report[1:3]:
            assert [(gate["gate"], gate["outcome"]) for gate in attempt["gates"]] == [
                ("contract", "PASS"), ("lint", "FAIL"),
            ]
        assert ("T02", "fixture-fast", 2) in compacted
        assert attempts_report[2]["transport_evidence"]["native"]["compactions"] > 0
        stopped_attempts = attempts_report[5:6] if continuity else attempts_report[4:6]
        for attempt in stopped_attempts:
            assert attempt["classification"] == "implementation_failure" and not attempt["gates"]
            assert attempt["transport_evidence"]["native"]["terminal"] == (
                "repeated_call" if continuity else "output_limit"
            )
        if continuity:
            assert len(metrics_start) == 2 and metrics_start[0] == metrics_start[1]
            assert [(gate["gate"], gate["outcome"]) for gate in attempts_report[4]["gates"]] == [
                ("contract", "PASS"), ("lint", "FAIL"),
            ]
            assert b"# discarded-repair" not in (files.root / "result.patch").read_bytes()
        for attempt in (attempts_report[0], attempts_report[3], *attempts_report[6:]):
            assert [(gate["gate"], gate["outcome"]) for gate in attempt["gates"]] == [
                ("contract", "PASS"), ("lint", "PASS"),
            ]
        assert b"from collections import" not in (files.root / "result.patch").read_bytes()
        assert (files.root / "repo/verification/test_report_contract.py").read_bytes() == package.files[
            "verification/test_report_contract.py"
        ]
    assert all(row["transport_evidence"]["native"]["terminal"] == "finished" and row["modified_files"] == 1
               for row in attempts_report if row["classification"] != "implementation_failure")
    assert sum(row["transport_evidence"]["native"]["batches"] for row in attempts_report) == (4 if lint_aligned else 2)
    observed_turns = sum(request_index.values())
    assert observed_turns == {"original": 22, "lint-aligned": 36, "continuity": 39}[case]
    assert sum(row["usage"]["input_tokens"] for row in attempts_report) == observed_turns * 30
    assert sum(row["usage"]["output_tokens"] for row in attempts_report) == observed_turns * 10
    assert report["results"][0]["application_paths"] == sorted(MODULES)
    assert b"return name\n" not in (files.root / "result.patch").read_bytes()
    assert b"# refine" not in (files.root / "result.patch").read_bytes()
    assert development.source_snapshot(source, package).tree == preview.source_tree
    lifecycle = [json.loads(path.read_bytes()) for path in files.root.glob("*/*/lifecycle.json")]
    assert len(lifecycle) >= 21 and all(row["state"] == "REMOVED" and not row["transport_uncertain"] for row in lifecycle)
    if destination := os.environ.get("AF058_EVIDENCE_OUT"):
        report.pop("source", None)
        report["verified_toolchain"] = preview.native_image.model_dump(mode="json")
        report["removed_lifecycle_records"] = len(lifecycle)
        report["synthetic_request_count"] = observed_turns
        if continuity:
            report["retained_feedback"] = metrics_start
        path = Path(destination)
        if lint_aligned:
            path = path.with_stem(path.stem + "-" + case)
        path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
