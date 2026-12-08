"""AF02 command executor for an exact, offline Docker input projection."""

import hashlib
import json
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event

from .docker_backend import DockerBackend
from .gate_engine import GateContext, Observation, ProcessResult, redact
from .gate_spec import (
    CommandGate,
    GateError,
    IsolatedInvocation,
    file_digest,
    fingerprint,
    inside,
)
from .prompt_builder import _sensitive
from .repository import _directory, _entry
from .worktree import OwnedWorktree, Worktrees

_READY = b"AF04_VERIFIER_READY\n"
_SUMMARY = b"AF04_PYTEST_SUMMARY "
_PLUGIN = """\
class Inventory:
    def __init__(self):
        self.collected = []
        self.reports = []

    def pytest_collection_finish(self, session):
        self.collected = [item.nodeid for item in session.items]

    def pytest_runtest_logreport(self, report):
        self.reports.append([report.nodeid, report.when, report.outcome, hasattr(report, "wasxfail")])

    def summary(self):
        return {"collected": self.collected, "reports": self.reports}

"""
_LAUNCHER = _PLUGIN + """\
import hashlib, importlib.metadata, json, os, platform, socket, sys
from pathlib import Path

manifest, python, tool, version, targets, required = json.loads(sys.argv[1])
if (os.getuid(), os.getgid()) != (65532, 65532):
    raise SystemExit("Unexpected verifier user")
if {name for _, name in socket.if_nameindex()} != {"lo"}:
    raise SystemExit("Unexpected verifier networking")
for folder in ("/", "/workspace"):
    if not os.statvfs(folder).f_flag & os.ST_RDONLY:
        raise SystemExit("Verifier input or root mount is writable")
with open("/proc/self/status", encoding="ascii") as status:
    fields = dict(line.rstrip().split(":", 1) for line in status if ":" in line)
if int(fields["CapEff"].strip(), 16) != 0 or fields["NoNewPrivs"].strip() != "1":
    raise SystemExit("Unexpected verifier privilege")
if platform.python_version() != python or importlib.metadata.version(tool) != version:
    raise SystemExit("Verifier toolchain differs from approval")
os.chdir("/workspace")
actual = {}
for folder, dirs, names in os.walk(".", followlinks=False):
    for name in dirs + names:
        if Path(folder, name).is_symlink():
            raise SystemExit("Unexpected verifier input link")
    for name in names:
        path = Path(folder, name)
        if not path.is_file() or len(actual) >= len(manifest):
            raise SystemExit("Unexpected verifier input")
        with path.open("rb") as stream:
            data = stream.read(131073)
        if len(data) > 131072:
            raise SystemExit("Verifier input exceeds its byte bound")
        actual[path.as_posix()] = hashlib.sha256(data).hexdigest()
if actual != manifest:
    raise SystemExit("Verifier inputs differ from the approved Git projection")
os.environ.clear()
os.environ.update(
    HOME="/tmp", XDG_CACHE_HOME="/tmp", PATH="/usr/local/bin:/usr/bin:/bin", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
)
if tool == "pytest":
    print("AF04_VERIFIER_READY", file=sys.stderr, flush=True)
    import ctypes

    # Prevent same-UID candidate children from opening the verifier's procfs
    # descriptors or attaching a debugger to the trusted pytest parent.
    if os.getpid() != 1 or ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:
        raise SystemExit("Cannot protect trusted pytest process")
    import pytest
    inventory = Inventory()
    result = pytest.main([
        "-c", "/dev/null", "--noconftest", "--import-mode=importlib", "-p", "no:cacheprovider",
        "--rootdir=/workspace", "--basetemp=/tmp/pytest", *required,
    ], plugins=[inventory])
    print("AF04_PYTEST_SUMMARY " + json.dumps(inventory.summary(), separators=(",", ":")),
          file=sys.stderr, flush=True)
    sys.exit(result)

import stat
import tempfile

# The Windows-backed input mount can present a 100644 Git blob as 0777.
# Docker already checks that /tmp is the bounded, noexec tmpfs.
scratch = Path(tempfile.mkdtemp(prefix="af04-ruff-", dir="/tmp"))
total = 0
for name, digest in manifest.items():
    with Path(name).open("rb") as source:
        contents = source.read(131073)
    total += len(contents)
    if len(contents) > 131072 or total > 524288 or hashlib.sha256(contents).hexdigest() != digest:
        raise SystemExit("Ruff projection input differs from approval")
    target = scratch / name
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as stream:
        stream.write(contents)
    target.chmod(0o644)
    info = target.lstat()
    with target.open("rb") as stream:
        observed = stream.read(131073)
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o644
            or hashlib.sha256(observed).hexdigest() != digest):
        raise SystemExit("Ruff projection bytes or mode could not be verified")
os.chdir(scratch)
print("AF04_VERIFIER_READY", file=sys.stderr, flush=True)
os.execv(sys.executable, (sys.executable, "-IB", "-m", "ruff", "check", "--isolated", "--no-cache", *targets))
"""


def _pytest_summary(stderr: bytes, required: tuple[str, ...], exit_code: int) -> bool:
    lines = [line for line in stderr.splitlines() if line.startswith(_SUMMARY)]
    if len(lines) != 1 or not stderr.endswith(lines[0] + b"\n"):
        return False
    try:
        raw = lines[0][len(_SUMMARY):]
        data = json.loads(raw)
        if (not isinstance(data, dict) or set(data) != {"collected", "reports"}
                or json.dumps(data, separators=(",", ":")).encode() != raw):
            return False
        collected, reports = data["collected"], data["reports"]
        if (not isinstance(collected, list) or not all(isinstance(node, str) for node in collected)
                or sorted(collected) != sorted(required) or not isinstance(reports, list)
                or len(reports) > 3 * len(required)):
            return False
        outcomes = {}
        for row in reports:
            if not isinstance(row, list) or len(row) != 4:
                return False
            node, phase, outcome, xfail = row
            if (node not in required or phase not in ("setup", "call", "teardown")
                    or outcome not in ("passed", "failed", "skipped") or type(xfail) is not bool
                    or (node, phase) in outcomes):
                return False
            outcomes[node, phase] = (outcome, xfail)
    except (ValueError, RecursionError):
        return False
    if exit_code == 1:
        return ("failed", False) in outcomes.values()
    return len(outcomes) == len(required) * 3 and all(value == ("passed", False) for value in outcomes.values())


@dataclass(frozen=True)
class DockerVerifier:
    backend: DockerBackend
    worktrees: Worktrees
    owned: OwnedWorktree

    def run(self, argv, cwd, timeout, limit, cancel) -> ProcessResult:
        return ProcessResult("ERROR", detail="Verifier refuses unrestricted host commands", process_state="NOT_STARTED")

    @staticmethod
    def tools_available(backend: DockerBackend, invocation: IsolatedInvocation) -> bool:
        command = (
            "import importlib.metadata, platform, sys; "
            "print(platform.python_version()); print(importlib.metadata.version(sys.argv[1]))"
        )
        result = backend.run_offline(
            invocation.image, ("/usr/local/bin/python", "-IB", "-c", command, invocation.tool), 10, 1024, Event(),
        )
        return (
            (result.status, result.exit_code, result.process_state) == ("EXITED", 0, "COMPLETED")
            and result.stdout.splitlines() == [invocation.python.encode(), invocation.tool_version.encode()]
        )

    def check(self, invocation: IsolatedInvocation) -> Path:
        control = _directory(self.backend.state)
        if any(control.is_relative_to(Path(path)) for path in (self.owned.repository, self.owned.root)):
            raise GateError("Verifier control state must be outside the source and candidate repositories")
        docker = self.backend.executable
        if inside(docker.parent, docker.name, directory=False).resolve(strict=True) != docker:
            raise GateError("Docker executable must be canonical")
        if file_digest(docker) != invocation.docker_digest:
            raise GateError("Approved Docker executable digest changed")
        return control

    def run_isolated(self, gate: CommandGate, context: GateContext, observation: Observation, cancel) -> ProcessResult:
        invocation = gate.invocation
        if not isinstance(invocation, IsolatedInvocation):
            raise GateError("Verifier requires an isolated command approval")
        if cancel.is_set():
            return ProcessResult("INTERRUPTED", process_state="NOT_STARTED")
        control = self.check(invocation)
        if (context.verification_id is None or context.approval_digest is None
                or observation.candidate != context.candidate):
            raise GateError("Verifier requires a current AF02 verification intent")
        if any(_sensitive(path) for path in invocation.inputs):
            raise GateError("Sensitive paths cannot enter the verifier projection")
        files = self.worktrees.verifier_input(
            self.owned, context.candidate, invocation.inputs, invocation.trusted_tests,
        )
        manifest = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
        parameters = json.dumps(
            [manifest, invocation.python, invocation.tool, invocation.tool_version, invocation.targets,
             invocation.required_tests],
            sort_keys=True, separators=(",", ":"), ensure_ascii=True,
        )
        if len(parameters) > 16_384 or any(redact(name) != name for name in files):
            raise GateError("Verifier projection manifest exceeds the supported command bound")
        argv = ("/usr/local/bin/python", "-IB", "-c", _LAUNCHER, parameters)
        binding = {
            "context": fingerprint(context), "definition": fingerprint(gate), "projection": manifest,
            "launcher": hashlib.sha256(_LAUNCHER.encode()).hexdigest(),
        }
        digest = hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        run_id = digest[:32]
        # Use a second directory so the backend can exclusively create its lifecycle directory.
        staging = control / (run_id + "-input")
        staging.mkdir(mode=0o700)
        projection = staging / "projection"
        projection.mkdir(mode=0o755)
        for name, data in files.items():
            target = projection / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(data)
            target.chmod(0o644)
        self.backend._store(staging / "verification.json", {
            **binding, "execution_digest": digest, "run_id": run_id, "verification_id": context.verification_id,
            "candidate": context.candidate.sha,
        })
        result = self.backend.run_verifier(run_id, invocation.image, argv, projection, gate.timeout,
                                           gate.max_output, cancel)
        if result.status == "EXITED":
            if not result.stderr.startswith(_READY) or result.exit_code not in (0, 1):
                result = replace(result, status="ERROR", detail="Verifier startup or tool infrastructure failed")
            elif invocation.tool == "pytest" and not _pytest_summary(
                result.stderr, invocation.required_tests, result.exit_code,
            ):
                result = replace(result, status="ERROR", detail="Mandatory pytest execution missing or summary invalid")
            else:
                result = replace(result, stderr=result.stderr[len(_READY):])
        if result.process_state != "UNCERTAIN":
            try:
                self._verify_and_remove_inputs(projection, files)
            except (OSError, ValueError):
                result = replace(result, status="ERROR", detail="Verifier input integrity changed")
        return replace(result, execution_digest=digest, execution_id=run_id)

    @staticmethod
    def _verify_and_remove_inputs(projection: Path, files: dict[str, bytes]) -> None:
        expected_dirs = {projection}
        expected_items = {projection / name: data for name, data in files.items()}
        for path in expected_items:
            expected_dirs.update(parent for parent in path.parents if parent.is_relative_to(projection))
        for folder in expected_dirs:
            _directory(folder)
            expected = {path for path in expected_dirs | expected_items.keys() if path.parent == folder}
            if set(folder.iterdir()) != expected:
                raise GateError("Unexpected verifier input path")
        for path, data in expected_items.items():
            _entry(path, directory=False)
            if path.stat().st_nlink != 1:
                raise GateError("Unexpected verifier input hard link")
            with path.open("rb") as stream:
                if stream.read(len(data) + 1) != data:
                    raise GateError("Verifier input bytes changed")
        for path in expected_items:
            path.unlink()
        for folder in sorted(expected_dirs, key=lambda path: len(path.parts), reverse=True):
            folder.rmdir()
