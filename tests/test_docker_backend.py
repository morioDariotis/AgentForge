import io
import json
import sys
import tarfile
from importlib import import_module
from threading import Event

import pytest

pytest.importorskip("pydantic")
backend = import_module("agentforge.docker_backend")
workspace = import_module("agentforge.docker_workspace")
ProcessResult = backend.ProcessResult
IMAGE = "sha256:" + "a" * 64
CONTAINER = "b" * 64


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file-handle sharing semantics")
@pytest.mark.parametrize("release", [True, False])
def test_atomic_record_replacement_with_real_windows_read_handle(tmp_path, monkeypatch, release):
    target = tmp_path / "record.json"
    target.write_text('{"old": true}', encoding="utf-8")
    delays = []
    with target.open("rb") as held:
        def wait(delay):
            delays.append(delay)
            assert json.loads(target.read_bytes()) == {"old": True}
            if release:
                held.close()

        monkeypatch.setattr(backend, "sleep", wait)
        if release:
            backend.DockerBackend._store(target, {"new": True})
        else:
            with pytest.raises(PermissionError) as error:
                backend.DockerBackend._store(target, {"new": True})
            assert error.value.winerror in (5, 32, 33)

    assert delays == ([0.02] if release else [0.02, 0.04, 0.08, 0.16, 0.32])
    assert json.loads(target.read_bytes()) == ({"new": True} if release else {"old": True})
    assert list(tmp_path.iterdir()) == [target]


class FixtureEngine:
    def __init__(self):
        self.calls = []
        self.available = True
        self.volume = b"null"
        self.remove = True
        self.owner = True

    def run(self, argv, cwd, timeout, limit, cancel):
        args = argv[5:]
        self.calls.append(args)
        if args[0] == "info":
            return ProcessResult("EXITED", int(not self.available), b"linux")
        if args[:2] == ("image", "inspect"):
            return ProcessResult("EXITED", 0, self.volume)
        if args[0] == "create":
            self.run_id = args[4].partition("=")[2]
            record = cwd / self.run_id / "lifecycle.json"
            assert json.loads(record.read_text())["state"] == "CREATING"
            return ProcessResult("EXITED", 0, CONTAINER.encode())
        if args[:2] == ("container", "inspect"):
            return ProcessResult("EXITED", 0, self.run_id.encode() if self.owner else b"someone-else")
        if args[:2] == ("container", "start"):
            record = cwd / self.run_id / "lifecycle.json"
            assert json.loads(record.read_text())["state"] == "STARTING"
            assert timeout == 3 and limit == 1024
            return ProcessResult("TIMEOUT")
        if args[:2] == ("container", "rm"):
            return ProcessResult("EXITED", int(not self.remove), CONTAINER.encode())
        pytest.fail(f"Unexpected Docker arguments {args}")


def fixture(tmp_path):
    engine = FixtureEngine()
    return backend.DockerBackend(tmp_path / "docker.exe", tmp_path, engine), engine


def test_offline_lifecycle_and_exact_boundary(tmp_path):
    docker, engine = fixture(tmp_path)
    result = docker.run_offline(IMAGE, ("/bin/echo", "fixture"), 3, 1024, Event())
    assert result.status == "TIMEOUT" and result.process_state == "COMPLETED"
    creation = engine.calls[2]
    assert creation[5:] == (
        "--pull", "never", "--network", "none", "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--user", "65532:65532",
        "--cpus", "2", "--memory", "1g", "--memory-swap", "1g", "--pids-limit", "64",
        "--log-driver", "none", "--init",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777",
        "--workdir", "/tmp", "--entrypoint", "/bin/echo", IMAGE, "fixture",
    )
    assert json.loads((tmp_path / engine.run_id / "lifecycle.json").read_text())["state"] == "REMOVED"


@pytest.mark.parametrize("available,volume", [(False, b"null"), (True, b'{"work":{}}')])
def test_missing_engine_or_image_volumes_refused(tmp_path, available, volume):
    docker, engine = fixture(tmp_path)
    engine.available, engine.volume = available, volume
    result = docker.run_offline(IMAGE, ("/bin/echo",), 3, 1024, Event())
    assert result.process_state == "NOT_STARTED"
    assert not list(tmp_path.iterdir())


def test_recovery_requires_positive_ownership(tmp_path):
    docker, engine = fixture(tmp_path)
    engine.remove = False
    assert docker.run_offline(IMAGE, ("/bin/echo",), 3, 1024, Event()).process_state == "UNCERTAIN"
    engine.owner = False
    assert not docker.recover(engine.run_id)
    assert engine.calls[-1][:2] == ("container", "inspect")
    engine.owner = engine.remove = True
    assert docker.recover(engine.run_id)


def test_container_removal_does_not_clear_unreconciled_transport(tmp_path, monkeypatch):
    docker, engine = fixture(tmp_path)

    def timeout(*args, **kwargs):
        state = json.loads((tmp_path / engine.run_id / "lifecycle.json").read_text())
        assert state["state"] == "STARTING" and state["transport_uncertain"]
        return ProcessResult("TIMEOUT", process_state="COMPLETED")

    monkeypatch.setattr(backend, "supervise", timeout)
    original_remove = docker._remove

    def remove(owner, container):
        record = json.loads((tmp_path / owner / "execution.json").read_text())
        assert record["status"] == "TIMEOUT" and record["cleanup"] == "pending"
        return original_remove(owner, container)

    monkeypatch.setattr(docker, "_remove", remove)
    identity = backend.LocalIdentity(
        endpoint="http://127.0.0.1:11434", version="fixture", model="fixture",
        digest="a" * 64, size=1, context_length=4096,
    )
    result = docker.run_attached(IMAGE, ("/bin/echo",), 3, 1024, Event(), identity=identity)
    assert result.process_state == "UNCERTAIN"
    assert not docker.recover(engine.run_id)
    assert json.loads((tmp_path / engine.run_id / "execution.json").read_text())["cleanup"] == "removed"


@pytest.mark.parametrize("remove", [True, False])
def test_settled_pipe_failure_is_not_an_export_success_and_keeps_diagnostics(tmp_path, monkeypatch, remove):
    docker, simulated = fixture(tmp_path)
    failure = {"operation": "stdin.close", "exception": "OSError", "errno": 22, "winerror": 6,
               "message": "Invalid argument", "traceback": ["local_transport.py:1 supervise"]}
    observation = backend.AttachedResult(
        "ERROR", 0, detail="Invalid argument (stdin.close)", process_state="COMPLETED", duration_seconds=1.5,
        inference={"received": 1, "authorized": 1, "forwarded": 1, "completed": 1, "http_status": [200]},
        failures=(failure,), pipe_cleanup={"stdin": "closed_with_error", "stdout": "closed", "stderr": "closed"},
        upstream_state="SETTLED", upstream_finished=1,
    )
    monkeypatch.setattr(backend, "supervise", lambda *a, **k: observation)
    if not remove:
        def fail_remove(*_):
            raise OSError(22, "private cleanup message")

        monkeypatch.setattr(docker, "_remove", fail_remove)
    identity = backend.LocalIdentity(endpoint="http://127.0.0.1:11434", version="fixture", model="fixture",
                                     digest="a" * 64, size=1, context_length=4096)
    result = docker.run_attached(IMAGE, ("/bin/echo",), 3, 1024, Event(), identity=identity)
    assert result.status == "ERROR" and result.exit_code == 0
    assert result.process_state == ("COMPLETED" if remove else "UNCERTAIN")
    raw = json.loads((tmp_path / simulated.run_id / "execution.json").read_text())
    assert raw["inference"]["completed"] == 1 and raw["transport_failures"] == [failure]
    assert raw["transport_state"] == "COMPLETED" and raw["upstream_state"] == "SETTLED"
    if remove:
        assert raw["cleanup"] == "removed" and docker.recover(simulated.run_id)
    else:
        assert raw["cleanup"] == "unresolved" and raw["cleanup_failure"]["operation"] == "docker.remove"
        assert "private cleanup message" not in repr(raw)


def test_invalid_image_or_cancelled_run_never_reaches_engine(tmp_path):
    docker, engine = fixture(tmp_path)
    with pytest.raises(backend.DockerBoundaryError, match="image ID"):
        docker.run_offline("latest", ("/bin/echo",), 3, 1024, Event())
    cancel = Event()
    cancel.set()
    assert docker.run_offline(IMAGE, ("/bin/echo",), 3, 1024, cancel).process_state == "NOT_STARTED"
    assert not engine.calls


def archive(*entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as package:
        for path, kind in entries:
            member = tarfile.TarInfo(path)
            member.type = kind
            if kind == tarfile.REGTYPE:
                member.size = 8
                package.addfile(member, io.BytesIO(b"verified"))
            else:
                member.linkname = "outside"
                package.addfile(member)
    return buffer.getvalue()


def test_fixture_export_returns_only_validated_bytes():
    assert workspace.fixture_export(archive(("result.txt", tarfile.REGTYPE))) == b"verified"


@pytest.mark.parametrize("entries", [
    (("../result.txt", tarfile.REGTYPE),),
    (("result.txt", tarfile.SYMTYPE),),
    (("result.txt", tarfile.LNKTYPE),),
    (("result.txt", tarfile.REGTYPE), ("outside", tarfile.REGTYPE)),
    (("result.txt", tarfile.REGTYPE), ("result.txt", tarfile.REGTYPE)),
])
def test_fixture_export_rejects_non_scope_entries(entries):
    with pytest.raises(backend.DockerBoundaryError):
        workspace.fixture_export(archive(*entries))
