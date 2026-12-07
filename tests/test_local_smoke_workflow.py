import base64
import io
import json
import tarfile
from importlib import import_module
from threading import Event

import pytest

pytest.importorskip("pydantic")
smoke = import_module("agentforge.local_smoke")
docker = import_module("agentforge.docker_backend")
image = "sha256:" + "a" * 64


class Engine:
    def __init__(self, expected, extra):
        self.containers = {}
        self.volumes = {}
        self.calls = []
        self.writer = None
        self.expected = expected
        self.extra = extra

    def run(self, argv, cwd, timeout, limit, cancel):
        args = argv[5:]
        self.calls.append(args)
        command = args[:2]
        value = args[-1]

        def result(output):
            return docker.ProcessResult("EXITED", 0, output)

        if args[0] == "info":
            return result(b"linux")
        if command == ("image", "inspect"):
            return result(b"null" if "Volumes" in args[3] else json.dumps({
                "org.agentforge.opencode.version": "2.4.3", "org.agentforge.opencode.sha256": "b" * 64,
            }).encode())
        if command == ("volume", "create"):
            assert "type=tmpfs" in args and any("size=8388608" in item for item in args)
            self.volumes[value] = value.removeprefix("agentforge-")
            return result(value.encode())
        if command == ("volume", "inspect"):
            if "Options" in args[3]:
                return result(json.dumps({"type": "tmpfs", "device": "tmpfs", "o": docker.VOLUME_OPTIONS}).encode())
            return result(self.volumes[value].encode())
        if command == ("volume", "rm"):
            assert not self.containers
            assert list(cwd.glob("requests/*/result.json")) or self.extra
            self.volumes.pop(value)
            return result(value.encode())
        if args[0] == "create":
            owner = args[4].partition("=")[2]
            cid = f"{len(self.calls):064x}"
            self.containers[cid] = owner, args
            assert args[args.index("--network") + 1] == "none"
            mount = args[args.index("--mount") + 1]
            assert mount.startswith("type=volume,source=agentforge-")
            if "/opt/agentforge/run_opencode.py" in args:
                self.writer = cid
            return result(cid.encode())
        if command == ("container", "inspect"):
            if "HostConfig" in args[3]:
                config = self.containers[value][1]
                mount = config[config.index("--mount") + 1]
                name = mount.split(",")[1].removeprefix("source=")
                return result("\n".join(map(json.dumps, (
                    {"NetworkMode": "none", "ReadonlyRootfs": True, "Privileged": False, "PidMode": "",
                     "Memory": 1_073_741_824, "NanoCpus": 2_000_000_000, "PidsLimit": 64},
                    [{"Type": "volume", "Name": name, "Destination": "/workspace",
                      "RW": not mount.endswith(",readonly")}], "65532:65532",
                ))).encode())
            return result(b"true" if "Running" in args[3] else self.containers[value][0].encode())
        if command == ("container", "rm"):
            self.containers.pop(value)
            return result(value.encode())
        if command == ("container", "start"):
            entry = self.containers[value][1]
            if "/opt/agentforge/probe_workspace.py" in entry:
                return result(b"WORKSPACE_PROBE_OK")
            if "/opt/agentforge/export_workspace.py" in entry:
                assert self.writer not in self.containers
                assert entry[entry.index("--mount") + 1].endswith(",readonly")
                buffer = io.BytesIO()
                with tarfile.open(fileobj=buffer, mode="w") as archive:
                    for name in (("result.txt", "extra") if self.extra else ("result.txt",)):
                        item = tarfile.TarInfo(name)
                        item.size = len(self.expected)
                        archive.addfile(item, io.BytesIO(self.expected))
                return result(buffer.getvalue())
            return result(value.encode())
        pytest.fail(f"Unexpected Docker operation {args}")


@pytest.mark.parametrize(("output", "extra", "outcome"), [
    (smoke.SMOKE_BYTES, False, "PASS"), (b"wrong", False, "FAIL"), (smoke.SMOKE_BYTES, True, None),
])
def test_prepare_approved_workspace_export_and_af02(tmp_path, monkeypatch, output, extra, outcome):
    engine = Engine(output, extra)
    backend = docker.DockerBackend(tmp_path / "docker.exe", tmp_path, engine)
    identity = docker.LocalIdentity(
        endpoint=smoke.ENDPOINT, version="fixture", model=smoke.MODEL, digest="c" * 64, size=1, context_length=8192,
    )
    monkeypatch.setattr(smoke, "observe_identity", lambda *_: identity)

    def supervised(argv, cwd, endpoint, model, **kwargs):
        assert argv[-1] == engine.writer and argv[-2] == "--interactive"
        assert (endpoint, model) == (smoke.ENDPOINT, smoke.MODEL)
        event = b"AF03_EVENT " + base64.b64encode(b'{"type":"step_finish","part":{}}')
        return docker.ProcessResult("EXITED", 0, stderr=event, process_state="COMPLETED")

    monkeypatch.setattr(docker, "supervise", supervised)
    preview = smoke.prepare(backend, image)
    run_id = preview["request"]["run_id"]
    with pytest.raises(docker.DockerBoundaryError, match="approval|Approval"):
        smoke.execute(backend, run_id, "0" * 64, Event())
    assert not engine.volumes
    if extra:
        with pytest.raises(docker.DockerBoundaryError, match="single-file"):
            smoke.execute(backend, run_id, preview["approval"], Event())
    else:
        report = smoke.execute(backend, run_id, preview["approval"], Event())
        assert report["evidence"]["gate"] == outcome and report["resources_removed"]
        assert report["evidence"]["events"][-1]["kind"] == "completion"
    assert not engine.volumes and not engine.containers
    with pytest.raises(docker.DockerBoundaryError, match="consumed"):
        smoke.execute(backend, run_id, preview["approval"], Event())


def test_interrupted_writer_never_exports_or_clears_uncertainty(tmp_path, monkeypatch):
    engine = Engine(smoke.SMOKE_BYTES, True)
    backend = docker.DockerBackend(tmp_path / "docker.exe", tmp_path, engine)
    identity = docker.LocalIdentity(
        endpoint=smoke.ENDPOINT, version="fixture", model=smoke.MODEL, digest="c" * 64, size=1, context_length=8192,
    )
    monkeypatch.setattr(smoke, "observe_identity", lambda *_: identity)
    monkeypatch.setattr(
        docker, "supervise", lambda *args, **kwargs: docker.ProcessResult("INTERRUPTED", process_state="COMPLETED"),
    )
    preview = smoke.prepare(backend, image)
    run_id = preview["request"]["run_id"]
    with pytest.raises(docker.DockerBoundaryError, match="did not finish cleanly"):
        smoke.execute(backend, run_id, preview["approval"], Event())
    assert not any("/opt/agentforge/export_workspace.py" in command for command in engine.calls)
    assert not list(tmp_path.glob("requests/*/result.json"))
    assert not engine.containers and not engine.volumes
    assert not backend.recover_workspace(run_id)
