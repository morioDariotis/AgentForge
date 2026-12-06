import hashlib
import io
import sys
from importlib import import_module
from pathlib import Path
from threading import Event

import pytest

pytest.importorskip("pydantic")
engine = import_module("agentforge.gate_engine")
spec = import_module("agentforge.gate_spec")
portable = import_module("agentforge.portable")
runtime = import_module("agentforge.runtime")


class FixtureExecutor:
    def __init__(self, result):
        self.result = result

    def run(self, argv, cwd, timeout, limit, cancel):
        assert isinstance(argv, tuple) and cwd.is_dir()
        return self.result


@pytest.fixture
def fixture(tmp_path):
    root = tmp_path / "candidate"
    root.mkdir()
    logs = tmp_path / "evidence"
    logs.mkdir()
    store = engine.EvidenceStore(logs, b"fixture verifier key only for tests" * 2)
    candidate = runtime.Candidate(sha="b" * 40, baseline_sha="a" * 40, plan_revision=1)
    context = engine.GateContext(project_id="fixture", task_id="T", attempt_version=4,
                                 candidate=candidate, dependencies={})
    return store, context, engine.Observation(root, candidate, ())


def command(code, *, timeout=2.0, limit=1024):
    exe = Path(sys.executable).resolve()
    invoke = spec.Invocation(
        executable=str(exe), executable_digest=spec.file_digest(exe),
        arguments=("-I", "-S", "-c", code), cwd=".",
    )
    declaration = portable.GateSpec(id="check", type="command", argv=["python", "descriptive"])
    gate = spec.CommandGate(id="check", declaration_digest=runtime.gate_digest(declaration),
                            required=True, timeout=timeout, max_output=limit, invocation=invoke)
    return declaration, gate, spec.ExecutionPolicy(commands=(invoke,), max_timeout=3.0, max_output=1024)


@pytest.mark.parametrize(
    ("process", "outcome"),
    [
        (("EXITED", 0), "PASS"), (("EXITED", 1), "FAIL"),
        (("EXITED", None), "ERROR"), (("ERROR", None), "ERROR"),
        (("TIMEOUT", None), "TIMEOUT"), (("INTERRUPTED", None), "INTERRUPTED"),
        (("LIMIT", None), "ERROR"),
    ],
)
def test_outcome_comes_from_execution_not_stdout(fixture, process, outcome):
    store, context, observation = fixture
    result = engine.ProcessResult(*process, stdout=b"PASS")
    receipt = engine.GateEngine(store, FixtureExecutor(result)).run(
        context, *command("pass"), lambda: observation,
    )
    record = store.read(receipt)
    assert record.outcome == outcome
    assert record.context == context
    assert record.exit_code == process[1]


def test_redaction_size_limit_and_corruption(fixture):
    store, context, observation = fixture
    # Form a credential-shaped fixture without embedding a reusable token.
    secret = b"ghp_" + b"notarealcredential" * 2
    executor = FixtureExecutor(engine.ProcessResult("EXITED", 0, stdout=b"token=" + secret))
    gate_engine = engine.GateEngine(store, executor)
    receipt = gate_engine.run(context, *command("pass"), lambda: observation)
    assert store.read(receipt).outcome == "PASS"
    artifact = store.directory / receipt.id / "stdout"
    assert secret not in artifact.read_bytes()
    artifact.write_bytes(b"tampered")
    with pytest.raises(spec.GateError, match="Artifact digest"):
        store.read(receipt)
    executor.result = engine.ProcessResult("EXITED", 0, stdout=b"x" * 50)
    limited = gate_engine.run(context, *command("pass", limit=10), lambda: observation)
    assert store.read(limited).diagnostic_code == "output_limit"
    assert not store.read(limited).artifacts


def test_snapshot_mismatch_and_cancel(fixture):
    store, context, observation = fixture
    gate_engine = engine.GateEngine(store, FixtureExecutor(engine.ProcessResult("EXITED", 0)))
    changed = engine.Observation(observation.worktree, observation.candidate, ("different",))
    snapshots = iter((observation, changed))
    assert store.read(gate_engine.run(context, *command("pass"), lambda: next(snapshots))).outcome == "ERROR"
    cancel = Event()
    cancel.set()
    assert store.read(gate_engine.run(context, *command("pass"), lambda: observation, cancel=cancel)).outcome == "INTERRUPTED"

    declaration, gate, policy = command("pass")

    class ChangedDeclaration:
        def run(self, *args):
            declaration.argv.append("changed during execution")
            return engine.ProcessResult("EXITED", 0)

    changed = engine.GateEngine(store, ChangedDeclaration()).run(
        context, declaration, gate, policy, lambda: observation,
    )
    assert store.read(changed).diagnostic_code == "snapshot_changed"


def test_timeout_uncertainty_survives_snapshot_mismatch(fixture):
    store, context, observation = fixture
    gate_engine = engine.GateEngine(store, FixtureExecutor(engine.ProcessResult("TIMEOUT")))
    changed = engine.Observation(observation.worktree, observation.candidate, ("changed",))
    snapshots = iter((observation, changed))
    record = store.read(gate_engine.run(context, *command("pass"), lambda: next(snapshots)))
    assert (record.outcome, record.diagnostic_code, record.process_state) == (
        "ERROR", "snapshot_changed", "UNCERTAIN",
    )


def test_output_read_failure_after_launch_is_uncertain(monkeypatch, tmp_path):
    class BrokenOutput(io.BytesIO):
        def read1(self, size):
            raise OSError("fixture: pipe read failed")

    class Process:
        stdout = BrokenOutput()
        stderr = io.BytesIO()
        returncode = None

        def poll(self):
            return self.returncode

        def kill(self):
            self.returncode = 1

        def wait(self, *, timeout):
            return self.returncode

    monkeypatch.setattr(engine.subprocess, "Popen", lambda *args, **kwargs: Process())
    result = engine.LocalExecutor().run(("trusted-fixture",), tmp_path, 1, 100, Event())
    assert (result.status, result.process_state) == ("ERROR", "UNCERTAIN")
    assert "Could not read" in result.detail


def test_explicit_skip_never_launches_the_executor(fixture):
    class NoExecutor:
        def run(self, *args):
            pytest.fail("Skipped gates cannot start an executor")

    store, context, observation = fixture
    gate_engine = engine.GateEngine(store, NoExecutor())
    receipt = gate_engine.run(context, *command("pass"), lambda: observation, skip_reason="Fixture unavailable")
    record = store.read(receipt)
    assert (record.outcome, record.exit_code, record.diagnostic) == ("SKIPPED", None, "Fixture unavailable")


@pytest.mark.parametrize(
    ("code", "timeout", "limit", "outcome"),
    [
        ("print('fixture')", 2.0, 1024, "PASS"),
        ("print('PASS'); raise SystemExit(4)", 2.0, 1024, "FAIL"),
        ("import time; time.sleep(2)", 0.1, 1024, "TIMEOUT"),
        ("print('a' * 10000)", 2.0, 100, "ERROR"),
    ],
)
def test_controlled_local_commands(fixture, code, timeout, limit, outcome):
    store, context, observation = fixture
    gate_engine = engine.GateEngine(store, engine.LocalExecutor())
    receipt = gate_engine.run(context, *command(code, timeout=timeout, limit=limit), lambda: observation)
    record = store.read(receipt)
    assert record.outcome == outcome
    if outcome in ("ERROR", "TIMEOUT"):
        assert record.process_state == "UNCERTAIN"


def test_missing_executable_and_invalid_path_are_nonpass(fixture):
    store, context, observation = fixture
    declaration, gate, policy = command("pass")
    missing = gate.invocation.model_copy(update={"executable": str(store.directory / "missing.exe")})
    gate_engine = engine.GateEngine(store, engine.LocalExecutor())
    receipt = gate_engine.run(context, declaration, gate.model_copy(update={"invocation": missing}),
                              policy.model_copy(update={"commands": (missing,)}), lambda: observation)
    assert (store.read(receipt).outcome, store.read(receipt).process_state) == ("ERROR", "NOT_STARTED")
    file = portable.GateSpec(id="file", type="file")
    definition = spec.FileGate(id=file.id, declaration_digest=runtime.gate_digest(file), required=True,
                               timeout=1.0, max_output=100, path="missing/leaf", predicate="absent", max_bytes=100)
    assert store.read(gate_engine.run(context, file, definition, policy, lambda: observation)).outcome == "ERROR"


def test_file_diff_and_manual_predicates(fixture):
    store, context, observation = fixture
    policy = spec.ExecutionPolicy(max_timeout=2, max_output=1024)
    gate_engine = engine.GateEngine(store, FixtureExecutor(engine.ProcessResult("ERROR")))
    (observation.worktree / "data").write_bytes(b"fixture")
    for kind, details, cls, expected in (
        ("file", {"path": "data", "predicate": "sha256", "max_bytes": 100,
                  "sha256": hashlib.sha256(b"fixture").hexdigest()}, spec.FileGate, "PASS"),
        ("diff", {"allowed_paths": ("src",)}, spec.DiffGate, "FAIL"),
        ("manual", {}, spec.ManualGate, "REVIEW_REQUIRED"),
    ):
        declaration = portable.GateSpec(id="check", type=kind)
        gate = cls(id=declaration.id, declaration_digest=runtime.gate_digest(declaration),
                   required=True, timeout=1, max_output=100, **details)
        observed = engine.Observation(observation.worktree, observation.candidate, ("other/file",))
        receipt = gate_engine.run(context, declaration, gate, policy, lambda observed=observed: observed)
        assert store.read(receipt).outcome == expected
