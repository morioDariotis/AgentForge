import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
from importlib import import_module
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest

pytest.importorskip("pydantic")
acceptance = import_module("agentforge.acceptance")
docker = import_module("agentforge.docker_backend")
engine = import_module("agentforge.gate_engine")
portable = import_module("agentforge.portable")
runtime = import_module("agentforge.runtime")
spec = import_module("agentforge.gate_spec")
verifier = import_module("agentforge.isolated_verifier")
worktree = import_module("agentforge.worktree")


NODE = "tests/test_value.py::test_value"
READY = b"AF04_VERIFIER_READY\n"


def summary(*outcomes):
    rows = [[NODE, phase, outcome, False]
            for phase, outcome in zip(("setup", "call", "teardown"), outcomes, strict=True)]
    return READY + b"AF04_PYTEST_SUMMARY " + json.dumps(
        {"collected": [NODE], "reports": rows}, separators=(",", ":"),
    ).encode() + b"\n"


def build(root, docker_executable, image, python, version, *, tool="pytest", value="1", protected=True, skip=False):
    source, trees, state, logs = (root / name for name in ("source", "trees", "control", "logs"))
    for folder in (source, trees, state, logs):
        folder.mkdir(parents=True)
    test = "tests/test_value.py"
    module = "src/value.py"
    (source / "tests").mkdir()
    (source / "src").mkdir()
    (source / test).write_bytes(
        b"import pytest\n\n@pytest.mark.skip\ndef test_value():\n    assert False\n" if skip else
        b"import subprocess\nimport sys\n\ndef test_value():\n"
        b"    result = subprocess.run([sys.executable, '-IB', '-c', "
        b"\"import runpy; print(runpy.run_path('/workspace/src/value.py')['VALUE'])\"], "
        b"capture_output=True, timeout=5)\n"
        b"    assert (result.returncode, result.stdout, result.stderr) == (0, b'2\\n', b'')\n"
    )
    (source / module).write_bytes(b"VALUE = 1\n")
    (source / "private.txt").write_bytes(b"never projected")
    manager = worktree.Worktrees(trees)
    manager._git(source, "init", "-b", "fixture")
    manager._git(source, "add", "--", ".")
    manager._git(source, "commit", "-m", "Verifier fixture baseline")
    baseline = manager._git(source, "rev-parse", "HEAD").stdout.decode().strip()
    owned = manager.create(source, baseline)
    declaration = portable.GateSpec(id="verify", type="command", argv=[tool])
    task = portable.Task(id="T", milestone="M", title="Verifier fixture", spec="task.md",
                         objective="Set VALUE to 2", depends_on=[], scope=["src"],
                         acceptance=["Independent test sees VALUE == 2"], gates=[declaration])
    review = runtime.Review(reviewer="Fixture operator", reference="verifier-fixture")
    plan = portable.PortablePlan(schema_version=1, revision=1, milestones=[portable.Milestone(id="M")], tasks=[task])
    store = runtime.RuntimeStore(root / "runtime.sqlite")
    store.initialize("fixture", source, baseline, plan)
    store.approve(task.id, review, expected=store.view().version)
    store.ready(task.id, expected=store.view().version)
    store.start(task.id, "fixture", expected=store.view().version)
    (Path(owned.root) / module).write_bytes(f"VALUE = {value}\n".encode())
    sha = manager.checkpoint(owned, ("src",), "Fixture candidate") if value != "1" else baseline
    candidate = runtime.Candidate(sha=sha, baseline_sha=baseline, plan_revision=1)
    view = store.view()
    store.finish(task.id, runtime.Attempt(id="fixture", outcome="EXITED", exit_code=0), expected=view.version,
                 attempt_version=view.version, candidate=candidate)
    invocation = spec.IsolatedInvocation(
        image=image, docker_digest=spec.file_digest(docker_executable), python=python, tool=tool,
        tool_version=version, inputs=(module, test) if tool == "pytest" else (module,),
        targets=(test,) if tool == "pytest" else (module,),
        trusted_tests=(test,) if tool == "pytest" else (), required_tests=(NODE,) if tool == "pytest" else (),
    )
    gate = spec.CommandGate(id="verify", declaration_digest=runtime.gate_digest(declaration), required=True,
                            invocation=invocation, timeout=30, max_output=4096)
    approval = acceptance.GateApproval(
        project_id="fixture", subject="task", identifier=task.id, revision=1, baseline_sha=baseline,
        scope=("src",), gates=(gate,), policy=spec.ExecutionPolicy(commands=(invocation,), max_timeout=30,
                                                                  max_output=4096),
        protected=("tests",) if protected else (), decision=review,
    )
    key = secrets.token_bytes(32)
    key_path = root / "evidence.key"
    with key_path.open("xb") as stream:
        stream.write(key)
    key_path.chmod(0o600)
    evidence = engine.EvidenceStore(logs, key)
    return store, manager, owned, approval, evidence, state


class FixtureBackend:
    def __init__(self, path, state, result):
        self.executable, self.state, self.result = path, state, result
        self.calls = []

    def _store(self, path, payload):
        docker.DockerBackend._store(path, payload)

    def run_verifier(self, run_id, image, argv, inputs, timeout, limit, cancel):
        self.calls.append(run_id)
        assert inputs.parent.parent == self.state and image == "sha256:" + "1" * 64
        assert (inputs / "src/value.py").read_bytes() == b"VALUE = 2\n"
        assert not (inputs / "private.txt").exists()
        assert not (inputs / ".git").exists()
        manifest, *_ = json.loads(argv[-1])
        assert manifest["src/value.py"] == hashlib.sha256(b"VALUE = 2\n").hexdigest()
        assert timeout == 30 and limit == 4096 and not cancel.is_set()
        return self.result


@pytest.mark.parametrize(("status", "code", "settled", "stderr", "expected"), [
    ("EXITED", 0, "COMPLETED", summary("passed", "passed", "passed"), "PASS"),
    ("EXITED", 1, "COMPLETED", summary("passed", "failed", "passed"), "FAIL"),
    ("EXITED", 0, "COMPLETED", summary("passed", "skipped", "passed"), "ERROR"),
    ("EXITED", 0, "COMPLETED", b"AF04_VERIFIER_READY\n", "ERROR"),
    ("EXITED", 1, "COMPLETED", b"Unexpected verifier networking\n", "ERROR"),
    ("EXITED", 0, "COMPLETED", b"Unexpected verifier input mount\n", "ERROR"),
    ("TIMEOUT", None, "COMPLETED", b"", "TIMEOUT"),
    ("INTERRUPTED", None, "COMPLETED", b"", "INTERRUPTED"),
    ("LIMIT", None, "COMPLETED", b"", "ERROR"),
    ("EXITED", 0, "UNCERTAIN", summary("passed", "passed", "passed"), "ERROR"),
])
def test_authenticated_isolated_outcomes(tmp_path, status, code, settled, stderr, expected):
    exe = tmp_path / "docker.exe"
    exe.write_bytes(b"deterministic backend")
    store, manager, owned, approval, evidence, state = build(
        tmp_path, exe, "sha256:" + "1" * 64, "3.12.13", "9.0.2", value="2",
    )
    backend = FixtureBackend(exe, state, engine.ProcessResult(status, code, b"bounded", stderr, process_state=settled))
    service = acceptance.AcceptanceService(
        store, manager, owned, engine.GateEngine(evidence, verifier.DockerVerifier(backend, manager, owned)),
    )
    receipt = service.verify(approval, "verify")
    signed = evidence.read(receipt)
    assert signed.outcome == expected and signed.process_state == settled
    assert signed.execution_id == backend.calls[0] and signed.execution_digest.startswith(signed.execution_id)
    assert signed.context.candidate == store.view().tasks["T"].candidate
    assert bool(store.view().verification) == (settled == "UNCERTAIN")
    assert (state / (signed.execution_id + "-input") / "projection").exists() == (settled == "UNCERTAIN")


@pytest.mark.parametrize("reason", ["protected", "snapshot", "cancelled", "docker_digest", "trusted_test", "host"])
def test_rejects_before_launch(tmp_path, reason):
    exe = tmp_path / "docker.exe"
    exe.write_bytes(b"deterministic backend")
    store, manager, owned, approval, evidence, state = build(
        tmp_path, exe, "sha256:" + "1" * 64, "3.12.13", "9.0.2", value="2", protected=reason != "protected",
    )
    backend = FixtureBackend(exe, state, engine.ProcessResult("EXITED", 0))
    executor = verifier.DockerVerifier(backend, manager, owned)
    if reason == "host":
        executor = engine.LocalExecutor()
    service = acceptance.AcceptanceService(store, manager, owned, engine.GateEngine(evidence, executor))
    cancel = Event()
    if reason == "cancelled":
        cancel.set()
    if reason == "docker_digest":
        exe.write_bytes(b"substitution")
    if reason == "snapshot":
        (Path(owned.root) / "src/value.py").write_bytes(b"VALUE = 9\n")
    if reason == "trusted_test":
        candidate = store.view().tasks["T"].candidate
        (Path(owned.root) / "tests/test_value.py").write_bytes(b"pass\n")
        manager._git(Path(owned.root), "add", "--", "tests/test_value.py")
        manager._git(Path(owned.root), "commit", "-m", "Tampered fixture test")
        sha = manager._git(Path(owned.root), "rev-parse", "HEAD").stdout.decode().strip()
        with pytest.raises(spec.GateError, match="Trusted test differs"):
            manager.verifier_input(owned, candidate.model_copy(update={"sha": sha}),
                                   ("tests/test_value.py",), ("tests/test_value.py",))
        return
    if reason == "protected":
        with pytest.raises(spec.GateError, match="must be protected"):
            service.verify(approval, "verify")
    else:
        result = evidence.read(service.verify(approval, "verify", cancel=cancel))
        assert result.outcome == ("INTERRUPTED" if reason == "cancelled" else "ERROR")
        assert not result.execution_id
    assert backend.calls == []


def test_ruff_projection_rejects_executable_git_entry(tmp_path):
    exe = tmp_path / "docker.exe"
    exe.write_bytes(b"fixture")
    store, manager, owned, _, _, _ = build(
        tmp_path, exe, "sha256:" + "1" * 64, "3.12.16", "0.17.6", tool="ruff", value="2",
    )
    root = Path(owned.root)
    name = "src/value.py"
    manager._git(root, "update-index", "--chmod=+x", "--", name)
    manager._git(root, "commit", "-m", "Synthetic executable Git entry")
    sha = manager._git(root, "rev-parse", "HEAD").stdout.decode().strip()
    assert manager._tree_entries(root, sha)[name][0] == b"100755"
    candidate = store.view().tasks["T"].candidate.model_copy(update={"sha": sha})
    with pytest.raises(spec.GateError, match="requires a non-executable Git blob"):
        manager.verifier_input(owned, candidate, (name,), ())


@pytest.mark.skipif(not os.environ.get("AF04_VERIFIER_IMAGE"), reason="requires the approved offline verifier image")
@pytest.mark.parametrize(("tool", "value", "expected", "skip"), [
    ("pytest", "2", "PASS", False), ("pytest", "3", "FAIL", False), ("ruff", "2", "PASS", False),
    ("pytest", "2", "ERROR", True),
])
def test_desktop_verifier_fixture(tmp_path, tool, value, expected, skip):
    exe = Path(shutil.which("docker")).resolve(strict=True)
    store, manager, owned, approval, evidence, state = build(
        tmp_path, exe, os.environ["AF04_VERIFIER_IMAGE"], os.environ["AF04_VERIFIER_PYTHON"],
        os.environ[f"AF04_VERIFIER_{tool.upper()}"], tool=tool, value=value, skip=skip,
    )
    backend = docker.DockerBackend(exe, state)
    if tool == "ruff":
        # Model the Windows-backed mount mode on Linux even if Docker Desktop's
        # host permission translation changes. EXE002 must still reject it.
        code = (
            "import os,sys; from pathlib import Path; "
            r"path=Path('/tmp/executable.py'); path.write_bytes(b'VALUE = 2\n'); path.chmod(0o777); "
            "os.execv(sys.executable, (sys.executable,'-IB','-m','ruff','check',"
            "'--isolated','--no-cache',str(path)))"
        )
        negative = backend.run_offline(
            os.environ["AF04_VERIFIER_IMAGE"], ("/usr/local/bin/python", "-IB", "-c", code), 10, 4096, Event(),
        )
        assert (negative.status, negative.exit_code, negative.process_state) == ("EXITED", 1, "COMPLETED")
        assert b"EXE002" in negative.stdout + negative.stderr
    service = acceptance.AcceptanceService(
        store, manager, owned, engine.GateEngine(evidence, verifier.DockerVerifier(backend, manager, owned)),
    )
    receipt = service.verify(approval, "verify")
    signed = evidence.read(receipt)
    assert signed.outcome == expected, signed
    assert signed.process_state == "COMPLETED"
    if tool == "pytest":
        saved = (evidence.directory / receipt.id / "stderr").read_bytes()
        assert b"AF04_PYTEST_SUMMARY " in saved
    if skip:
        assert signed.exit_code == 0 and "Mandatory pytest execution" in signed.diagnostic
    assert json.loads((state / signed.execution_id / "lifecycle.json").read_text())["state"] == "REMOVED"


@pytest.mark.parametrize(("status", "code", "state", "versions", "available"), [
    ("EXITED", 0, "COMPLETED", b"3.12.16\n9.2.0\n", True),
    ("EXITED", 0, "COMPLETED", b"3.12.13\n9.2.0\n", False),
    ("EXITED", 1, "COMPLETED", b"3.12.16\n", False),
    ("EXITED", 0, "UNCERTAIN", b"3.12.16\n9.2.0\n", False),
])
def test_offline_toolchain_preflight_uses_observed_versions(status, code, state, versions, available):
    class Probe:
        def run_offline(self, image, argv, timeout, limit, cancel):
            assert image == "sha256:" + "1" * 64
            assert argv[:3] == ("/usr/local/bin/python", "-IB", "-c") and argv[-1] == "pytest"
            assert timeout == 10 and limit == 1024 and not cancel.is_set()
            return engine.ProcessResult(status, code, versions, process_state=state)

    invocation = spec.IsolatedInvocation(
        image="sha256:" + "1" * 64, docker_digest="2" * 64, python="3.12.16", tool="pytest", tool_version="9.2.0",
        inputs=("tests/test_value.py",), targets=("tests/test_value.py",), trusted_tests=("tests/test_value.py",),
        required_tests=(NODE,),
    )
    assert verifier.DockerVerifier.tools_available(Probe(), invocation) is available


@pytest.mark.parametrize(("body", "code", "passes"), [
    ("assert True", 0, True), ("pytest.skip('skipped')", 0, False),
    ("pytest.xfail('expected')", 0, False), ("assert False", 1, True),
])
def test_actual_pytest_inventory(tmp_path, body, code, passes):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_value.py").write_text(f"import pytest\n\ndef test_value():\n    {body}\n")
    launcher = verifier._PLUGIN + """
import json, pytest, sys
inventory = Inventory()
exit_code = pytest.main(['--rootdir=.', *sys.argv[1:]], plugins=[inventory])
print('AF04_PYTEST_SUMMARY ' + json.dumps(inventory.summary(), separators=(',', ':')), file=sys.stderr)
sys.exit(exit_code)
"""
    result = subprocess.run(
        [sys.executable, "-IB", "-c", launcher, NODE], cwd=tmp_path, capture_output=True,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}, timeout=15, check=False,
    )
    assert result.returncode == code, result
    stderr = result.stderr.replace(b"\r\n", b"\n")
    assert verifier._pytest_summary(stderr, (NODE,), code) is passes
    assert not verifier._pytest_summary(stderr, (NODE + "_missing",), code)
    assert not verifier._pytest_summary(stderr.rstrip(), (NODE,), code)
    assert not verifier._pytest_summary(stderr + stderr, (NODE,), code)


@pytest.mark.skipif(not os.environ.get("AF04_BOUNDARY_IMAGE"), reason="requires a trusted local Python image")
def test_desktop_verifier_boundary(tmp_path):
    exe = Path(shutil.which("docker")).resolve(strict=True)
    state, inputs = tmp_path / "docker", tmp_path / "projection"
    state.mkdir()
    inputs.mkdir()
    (inputs / "approved.txt").write_bytes(b"allowed\n")
    (tmp_path / "outside.txt").write_bytes(b"not mounted\n")
    code = r"""
import errno, os, socket
from pathlib import Path

assert (os.getuid(), os.getgid()) == (65532, 65532)
assert {name for _, name in socket.if_nameindex()} == {"lo"}
assert Path("/workspace/approved.txt").read_bytes() == b"allowed\n"
assert not Path("/workspace/outside.txt").exists()
assert not Path("/workspace/.git").exists()
for target in ("/workspace/approved.txt", "/workspace/new.txt", "/untrusted.txt"):
    try:
        Path(target).write_text("no")
    except OSError as exc:
        assert exc.errno in (errno.EROFS, errno.EACCES)
    else:
        raise AssertionError("Unexpected write succeeded")
Path("/tmp/scratch.txt").write_text("allowed")
print("BOUNDARY_OK")
"""
    backend = docker.DockerBackend(exe, state)
    run_id = uuid4().hex
    result = backend.run_verifier(run_id, os.environ["AF04_BOUNDARY_IMAGE"],
                                  ("/usr/local/bin/python", "-IB", "-c", code), inputs, 10, 4096, Event())
    assert (result.status, result.exit_code, result.process_state, result.stdout.strip()) == (
        "EXITED", 0, "COMPLETED", b"BOUNDARY_OK",
    ), result
    assert (inputs / "approved.txt").read_bytes() == b"allowed\n"
    assert json.loads((state / run_id / "lifecycle.json").read_text())["state"] == "REMOVED"
