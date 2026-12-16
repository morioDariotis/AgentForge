"""Restricted Docker lifecycle primitives for disposable fixture execution."""

import json
import os
import re
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import Event
from time import sleep

from .diagnostics import (
    attached_events,
    bridge_events,
    failure_category,
    persisted_provider_errors,
    provider_connection_fault,
    safe_text,
)
from .gate_engine import LocalExecutor, ProcessResult
from .local_model_identity import LocalIdentity, observe_identity
from .local_transport import AttachedResult, describe_failure, supervise
from .native_diagnostics import native_events
from .native_limits import VERSION as NATIVE_VERSION
from .ollama_relay import RelayError
from .providers import redact

ENGINE = "npipe:////./pipe/docker_engine"
OWNER = "org.agentforge.fixture"
VOLUME_OPTIONS = "size=8388608,uid=65532,gid=65532,mode=0700,noexec,nosuid,nodev"
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
RUN_ID = re.compile(r"[0-9a-f]{32}")
NATIVE_FILES = ("container_bridge.py", "generic_workspace.py", "native_context.py", "native_limits.py", "native_tools.py",
                "native_worker.py", "probe_workspace.py", "workspace_bundle.py")
NATIVE_PROBE = """
import hashlib, os, stat, sys
from pathlib import Path
root = Path('/opt/agentforge')
assert os.geteuid() == os.getegid() == 65532
assert stat.S_IMODE(root.stat().st_mode) == 0o555
digest = hashlib.sha256()
digest.update(('.'.join(map(str, sys.version_info[:3])) + '\\n').encode('ascii'))
for name in sys.argv[1:]:
    path = root / name
    entry = path.lstat()
    assert stat.S_ISREG(entry.st_mode) and stat.S_IMODE(entry.st_mode) == 0o444
    digest.update(name.encode('ascii') + b'\\0' + hashlib.sha256(path.read_bytes()).digest())
sys.path.insert(0, str(root))
from native_limits import VERSION
print(VERSION, digest.hexdigest())
"""


class DockerBoundaryError(ValueError):
    """The isolated fixture cannot be run or safely reconciled."""


class DockerWriterFailure(DockerBoundaryError):
    def __init__(self, detail: str, result: ProcessResult):
        super().__init__(detail)
        self.result = result


class DockerBackend:
    """Windows-hosted backend with an offline Linux container boundary."""

    def __init__(self, executable: Path, state: Path, executor=None):
        if not executable.is_absolute() or not state.is_absolute():
            raise DockerBoundaryError("Docker executable and trusted state require absolute paths")
        self.executable = executable
        self.state = state
        self.executor = executor or LocalExecutor()
        self._native_images: dict[str, tuple[str, str]] = {}
        self.inference = None

    def cloud_identity(self, profile):
        if self.inference is None or not profile.startswith("cloud/"):
            raise DockerBoundaryError("No approved cloud inference session is available")
        return self.inference.policy.route_identity(profile.removeprefix("cloud/"))

    def _docker(self, argv, *, timeout=10, limit=8192, cancel=None):
        return self.executor.run(
            self._command(argv),
            self.state, timeout, limit, cancel if cancel is not None else Event(),
        )

    def _command(self, argv: tuple[str, ...]) -> tuple[str, ...]:
        return (str(self.executable), "--config", str(self.state), "--host", ENGINE, *argv)

    def discover(self) -> bool:
        result = self._docker(("info", "--format", "{{.OSType}}"))
        return result.status == "EXITED" and result.exit_code == 0 and result.stdout.strip() == b"linux"

    def toolchain(self, image: str) -> tuple[str, str]:
        if not self._image_allowed(image):
            raise DockerBoundaryError("The approved local image is unavailable")
        result = self._docker(("image", "inspect", "--format", "{{json .Config.Labels}}", image))
        if result.status != "EXITED" or result.exit_code != 0:
            raise DockerBoundaryError("Image provenance is unavailable")
        labels = json.loads(result.stdout)
        if not isinstance(labels, dict):
            raise DockerBoundaryError("Image provenance labels are unavailable")
        version, digest = (labels.get(f"org.agentforge.opencode.{key}", "") for key in ("version", "sha256"))
        if not re.fullmatch(r"2\.\d+\.\d+", version) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise DockerBoundaryError("Pinned OpenCode image provenance is unavailable")
        return version, digest

    def supports_workspace_bundle(self, image: str) -> bool:
        if not self._image_allowed(image):
            return False
        label = '{{index .Config.Labels "org.agentforge.workspace.bundle"}}'
        result = self._docker(("image", "inspect", "--format", label, image))
        return result.status == "EXITED" and result.exit_code == 0 and result.stdout.strip() == b"1"

    def native_toolchain(self, image: str) -> tuple[str, str]:
        if image in self._native_images:
            return self._native_images[image]
        if not self.supports_workspace_bundle(image):
            raise DockerBoundaryError("The approved native workspace image is unavailable")
        label = '{{index .Config.Labels "org.agentforge.native.version"}}'
        descriptor = self._docker(("image", "inspect", "--format", label, image))
        if descriptor.exit_code != 0 or descriptor.stdout.strip() != NATIVE_VERSION.encode("ascii"):
            raise DockerBoundaryError("Image does not declare the supported native worker")
        observed = self.run_offline(image, ("/usr/local/bin/python", "-IB", "-c", NATIVE_PROBE, *NATIVE_FILES),
                                    10, 1024, Event())
        fields = observed.stdout.decode("ascii", errors="replace").split()
        if ((observed.status, observed.exit_code, observed.process_state) != ("EXITED", 0, "COMPLETED")
                or len(fields) != 2 or fields[0] != NATIVE_VERSION or not re.fullmatch(r"[a-f0-9]{64}", fields[1])):
            raise DockerBoundaryError("Embedded native worker toolchain could not be verified")
        self._native_images[image] = (fields[0], fields[1])
        return self._native_images[image]

    def supports_workspace_deletion(self, image: str, model: str) -> bool:
        """No scoped unlink tool has been verified for the production runner."""
        return False

    @staticmethod
    def _name(run_id: str) -> str:
        if not RUN_ID.fullmatch(run_id):
            raise DockerBoundaryError("Invalid owned run identifier")
        return "agentforge-" + run_id

    def _creation(
        self, run_id: str, image: str, argv: tuple[str, ...], *, interactive=False,
        volume: str | None = None, readonly=False, probe_workspace=False, inputs: Path | None = None,
    ) -> tuple[str, ...]:
        if not IMAGE_ID.fullmatch(image):
            raise DockerBoundaryError("Use an explicitly provisioned local image ID")
        if not argv or not argv[0].startswith("/"):
            raise DockerBoundaryError("Use an absolute container tool path")
        if inputs is not None and (volume is not None or not inputs.is_absolute()
                                   or any(char in str(inputs) for char in ',"\r\n')):
            raise DockerBoundaryError("Invalid isolated verifier mount")
        return (
            "create", "--name", self._name(run_id), "--label", f"{OWNER}={run_id}",
            *(("--interactive",) if interactive else ()),
            "--pull", "never", "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--user", "65532:65532",
            *(("--ipc", "private") if inputs is not None else ()),
            "--cpus", "2", "--memory", "1g", "--memory-swap", "1g", "--pids-limit", "64",
            "--log-driver", "none", *(("--init",) if inputs is None else ("--init=false",)),
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777",
            *(("--tmpfs", "/workspace:rw,noexec,nosuid,nodev,size=8m,uid=65532,gid=65532,mode=0700")
              if probe_workspace else ()),
            *(("--mount", f"type=volume,source={volume},target=/workspace,volume-nocopy"
               + (",readonly" if readonly else "")) if volume is not None else ()),
            *(("--mount", f"type=bind,source={inputs},target=/workspace,readonly,bind-recursive=disabled")
              if inputs is not None else ()),
            "--workdir", "/tmp", "--entrypoint", argv[0], image, *argv[1:],
        )

    @staticmethod
    def _store(record: Path, payload: dict) -> None:
        temporary = record.with_suffix(f".{uuid.uuid4().hex}.tmp")
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            for delay in (0.02, 0.04, 0.08, 0.16, 0.32, None):
                try:
                    temporary.replace(record)
                    return
                except OSError as exc:
                    # Windows readers can briefly deny deletion of the previous record.
                    if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                        raise
                    sleep(delay)
        except BaseException:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise

    def _owned(self, run_id: str, container: str) -> bool:
        result = self._docker(("container", "inspect", "--format", f'{{{{index .Config.Labels "{OWNER}"}}}}', container))
        return result.status == "EXITED" and result.exit_code == 0 and result.stdout.strip() == run_id.encode()

    def _remove(self, run_id: str, container: str) -> bool:
        if not CONTAINER_ID.fullmatch(container) or not self._owned(run_id, container):
            return False
        result = self._docker(("container", "rm", "--force", container))
        return (
            result.status == "EXITED" and result.exit_code == 0
            and result.stdout.strip() in (container.encode(), container[:12].encode())
        )

    def recover(self, run_id: str) -> bool:
        """Remove a positively identified container from a previously interrupted fixture."""
        self._name(run_id)
        record = self.state / run_id / "lifecycle.json"
        payload = json.loads(record.read_text(encoding="utf-8"))
        if payload["run_id"] != run_id:
            raise DockerBoundaryError("Lifecycle record does not match the owned run")
        if payload["state"] == "REMOVED":
            return not payload.get("transport_uncertain", False)
        container = payload.get("container")
        if container is None:
            found = self._docker(("container", "inspect", "--format", "{{.Id}}", self._name(run_id)))
            if found.status != "EXITED" or found.exit_code != 0:
                # The daemon might still be handling the interrupted create request.
                return False
            container = found.stdout.decode("ascii", "replace").strip()
        if not self._remove(run_id, container):
            return False
        self._store(record, {**payload, "container": container, "state": "REMOVED"})
        diagnostics = record.with_name("execution.json")
        if diagnostics.is_file():
            saved = json.loads(diagnostics.read_text(encoding="utf-8"))
            self._store(diagnostics, {**saved, "cleanup": "removed_by_recovery"})
        return not payload.get("transport_uncertain", False)

    def recover_workspace(self, run_id: str) -> bool:
        """Recover abandoned workspace resources while preserving unresolved inference."""
        self._name(run_id)
        record = self.state / run_id / "workspace.json"
        payload = json.loads(record.read_text(encoding="utf-8"))
        if payload["run_id"] != run_id:
            raise DockerBoundaryError("Workspace record does not match the owned run")
        # A caller must first ensure the original owner is no longer executing.
        if payload.get("resources_removed"):
            return payload["state"] == "EVIDENCE_PERSISTED"
        for role in ("writer", "exporter", "probe"):
            owner = payload.get(role)
            if owner is None:
                continue
            self._name(owner)
            lifecycle = self.state / owner / "lifecycle.json"
            if lifecycle is not None and lifecycle.is_file():
                self.recover(owner)
                state = json.loads(lifecycle.read_text(encoding="utf-8"))
                if state["state"] != "REMOVED":
                    return False
        holder = payload.get("holder")
        if holder is None:
            found = self._docker(("container", "inspect", "--format", "{{.Id}}", self._name(payload["keeper"])))
            if found.status == "EXITED" and found.exit_code == 0:
                holder = found.stdout.decode("ascii", "replace").strip()
            elif payload["state"] != "CREATING":
                return False
        if holder is not None and not self._remove(payload["keeper"], holder):
            return False
        if not self._drop_volume(run_id):
            return False
        self._store(record, {**payload, "resources_removed": True})
        return payload["state"] == "EVIDENCE_PERSISTED"

    def run_offline(self, image: str, argv: tuple[str, ...], timeout: float, limit: int, cancel: Event) -> ProcessResult:
        return self._run(image, argv, timeout, limit, cancel)

    def run_verifier(self, run_id, image, argv, inputs, timeout, limit, cancel) -> ProcessResult:
        return self._run(image, argv, timeout, limit, cancel, owner=run_id, inputs=inputs)

    def run_attached(
        self, image: str, argv: tuple[str, ...], timeout: float, limit: int, cancel: Event, *,
        identity: LocalIdentity,
    ) -> ProcessResult:
        return self._run(image, argv, timeout, limit, cancel, relay=identity)

    def _volume_owned(self, run_id: str) -> bool:
        name = self._name(run_id)
        result = self._docker(("volume", "inspect", "--format", f'{{{{index .Labels "{OWNER}"}}}}', name))
        return result.status == "EXITED" and result.exit_code == 0 and result.stdout.strip() == run_id.encode()

    def _volume_ready(self, run_id: str) -> bool:
        if not self._volume_owned(run_id):
            return False
        result = self._docker(("volume", "inspect", "--format", "{{json .Options}}", self._name(run_id)))
        return result.status == "EXITED" and result.exit_code == 0 and json.loads(result.stdout) == {
            "type": "tmpfs", "device": "tmpfs", "o": VOLUME_OPTIONS,
        }

    def _drop_volume(self, run_id: str) -> bool:
        if not self._volume_owned(run_id):
            return False
        name = self._name(run_id)
        result = self._docker(("volume", "rm", name))
        return result.status == "EXITED" and result.exit_code == 0 and result.stdout.strip() == name.encode()

    def run_workspace(
        self, run_id: str, image: str, argv: tuple[str, ...], *, identity: LocalIdentity,
        timeout: float, limit: int, cancel: Event, persist: Callable[[ProcessResult, bytes], dict],
        seed: bytes | None = None,
        progress: Callable[[int, int], None] | None = None,
    ) -> dict:
        """Retain a quota-bounded volume until stopped-writer export and evidence persistence."""
        name = self._name(run_id)
        if cancel.is_set() or not self.discover() or not self._image_allowed(image):
            raise DockerBoundaryError("Workspace execution prerequisites unavailable")
        folder = self.state / run_id
        folder.mkdir()
        record = folder / "workspace.json"
        keeper, writer, exporter = (uuid.uuid4().hex for _ in range(3))
        payload = {"run_id": run_id, "keeper": keeper, "writer": writer, "exporter": exporter, "state": "CREATING"}
        self._store(record, payload)

        def transition(state: str) -> None:
            payload["state"] = state
            self._store(record, payload)

        created = self._docker((
            "volume", "create", "--driver", "local", "--label", f"{OWNER}={run_id}",
            "--opt", "type=tmpfs", "--opt", "device=tmpfs",
            "--opt", f"o={VOLUME_OPTIONS}", name,
        ), cancel=cancel)
        if created.status != "EXITED" or created.exit_code != 0 or created.stdout.strip() != name.encode():
            raise DockerBoundaryError(f"Volume creation requires recovery ({run_id})")
        if not self._volume_ready(run_id):
            raise DockerBoundaryError("Workspace volume ownership or quota options unverified")

        # A separate trusted holder keeps the tmpfs mounted across writer removal.
        transition("KEEPER_CREATING")
        keeper_args = self._creation(keeper, image, ("/usr/local/bin/python", "-c", "import time; time.sleep(900)"),
                                     volume=name)
        keeper_result = self._docker(keeper_args, cancel=cancel)
        holder = keeper_result.stdout.decode("ascii", "replace").strip()
        if keeper_result.status != "EXITED" or keeper_result.exit_code != 0 or not CONTAINER_ID.fullmatch(holder):
            raise DockerBoundaryError(f"Workspace holder creation requires recovery ({run_id})")
        if not self._owned(keeper, holder) or not self._workspace_container(holder, name, False):
            raise DockerBoundaryError("Workspace holder settings or ownership unverified")
        self._store(record, {**payload, "holder": holder})
        payload["holder"] = holder
        started = self._docker(("container", "start", holder), cancel=cancel)
        if started.status != "EXITED" or started.exit_code != 0:
            raise DockerBoundaryError(f"Workspace holder start requires recovery ({run_id})")

        try:
            probe = uuid.uuid4().hex
            payload["probe"] = probe
            transition("PROBING")
            probe_args = ("generic",) if seed is not None else ()
            checked = self._run(
                image, ("/usr/local/bin/python", "/opt/agentforge/probe_workspace.py", *probe_args), 10, 1024, cancel,
                owner=probe, volume=name,
            )
            if (checked.status, checked.exit_code, checked.process_state, checked.stdout.strip()) != (
                "EXITED", 0, "COMPLETED", b"WORKSPACE_PROBE_OK",
            ):
                raise DockerBoundaryError("Workspace containment probe failed")
            payload["workspace_probe"] = True
            transition("WRITING")
            extra = {"seed": seed} if seed is not None else {}
            if progress is not None:
                extra["progress"] = progress
            observation = self._run(image, argv, timeout, limit, cancel, relay=identity, owner=writer, volume=name,
                                    **extra)
            if observation.status != "EXITED" or observation.exit_code != 0 or observation.process_state != "COMPLETED":
                raise DockerWriterFailure(
                    f"Writer did not finish cleanly ({run_id}); see {self.state / writer / 'execution.json'}",
                    observation,
                )
            if cancel.is_set() or not self._volume_ready(run_id):
                raise DockerBoundaryError("Workspace export prerequisites unavailable")
            live = self._docker(("container", "inspect", "--format", "{{.State.Running}}", holder))
            if live.status != "EXITED" or live.exit_code != 0 or live.stdout.strip() != b"true":
                raise DockerBoundaryError("Workspace holder stopped before export")
            transition("EXPORTING")
            exporter_file = "generic_workspace.py" if seed is not None else "export_workspace.py"
            exporter_args = ("export",) if seed is not None else ()
            exported = self._run(
                image, ("/usr/local/bin/python", f"/opt/agentforge/{exporter_file}", *exporter_args),
                10, 524_288 if seed is not None else 32_768, cancel,
                owner=exporter, volume=name, readonly=True,
            )
            if exported.status != "EXITED" or exported.exit_code != 0 or exported.process_state != "COMPLETED":
                raise DockerBoundaryError(f"Workspace export failed ({run_id}); inspect lifecycle evidence")
            evidence = persist(observation, exported.stdout)
            payload["evidence"] = evidence
            transition("EVIDENCE_PERSISTED")
        except Exception as exc:
            payload["failure"] = redact(str(exc))[:1024]
            try:
                transition("WORKSPACE_FAILED")
            except OSError:
                # The last durable workspace state still requires reconciliation.
                pass
            raise
        finally:
            try:
                if self._remove(keeper, holder) and self._drop_volume(run_id):
                    payload["resources_removed"] = True
                    self._store(record, payload)
            except (OSError, DockerBoundaryError) as exc:
                payload.pop("resources_removed", None)
                payload["cleanup_failure"] = describe_failure("docker.workspace_cleanup", exc)
                try:
                    self._store(record, payload)
                except OSError:
                    pass
        return {"evidence": evidence, "resources_removed": payload.get("resources_removed", False)}

    def _image_allowed(self, image: str) -> bool:
        if not IMAGE_ID.fullmatch(image):
            return False
        inspected = self._docker(("image", "inspect", "--format", "{{json .Config.Volumes}}", image))
        return inspected.status == "EXITED" and inspected.exit_code == 0 and inspected.stdout.strip() in (b"null", b"{}")

    def _write_diagnostics(self, folder: Path, result: ProcessResult | None, cleanup: str, *, cleanup_failure=None) -> None:
        result = result or ProcessResult("ERROR", detail="Attached execution interrupted before result",
                                         process_state="UNCERTAIN")
        errors, counts, bridge, provider_exit = attached_events(result.stderr)
        lifecycle = bridge_events(result.stderr)
        if result.status == "LIMIT":
            counts["truncated"] += 1
        self._store(folder / "execution.json", {
            "status": result.status, "frontend_exit": result.exit_code, "provider_exit": provider_exit,
            "duration_seconds": getattr(result, "duration_seconds", None),
            "failure_stage": "attached_execution" if result.status != "EXITED" or result.exit_code else None,
            "reason": safe_text(result.detail), "category": failure_category(result, errors, provider_exit),
            "event_counts": counts,
            "bridge": bridge, "provider_errors": persisted_provider_errors(errors),
            "inference": getattr(result, "inference", None),
            "bridge_events": lifecycle,
            "provider_connection_fault": provider_connection_fault(result, errors, lifecycle, provider_exit),
            "transport_state": result.process_state, "cleanup": cleanup,
            "diagnostic_wire_bytes": getattr(result, "diagnostic_wire_bytes", None),
            "diagnostic_omitted": getattr(result, "diagnostic_omitted", None),
            "native_events": native_events(result.stderr),
            "transport_failures": list(getattr(result, "failures", ())),
            "pipe_cleanup": getattr(result, "pipe_cleanup", {}),
            "upstream_state": getattr(result, "upstream_state", None),
            "upstream_finished": getattr(result, "upstream_finished", None),
            "retryable_close": (isinstance(result, AttachedResult) and result.retryable_close
                                and not errors and provider_exit in (None, 0)),
            "cleanup_failure": cleanup_failure,
        })

    def _workspace_container(self, container: str, volume: str, readonly: bool) -> bool:
        format_ = "{{json .HostConfig}}\n{{json .Mounts}}\n{{json .Config.User}}"
        result = self._docker(("container", "inspect", "--format", format_, container), limit=24_576)
        if result.status != "EXITED" or result.exit_code != 0:
            return False
        try:
            host, mounts, user = map(json.loads, result.stdout.splitlines())
            expected = {
                "NetworkMode": "none", "ReadonlyRootfs": True, "Privileged": False, "PidMode": "",
                "Memory": 1_073_741_824, "NanoCpus": 2_000_000_000, "PidsLimit": 64,
            }
            workspace = [mount for mount in mounts if mount.get("Destination") == "/workspace"]
            others = [mount for mount in mounts if mount.get("Destination") != "/workspace"]
            return (
                user == "65532:65532" and all(host.get(key) == value for key, value in expected.items())
                and len(workspace) == 1 and workspace[0]["Type"] == "volume" and workspace[0]["Name"] == volume
                and workspace[0]["RW"] is (not readonly)
                and (not others or len(others) == 1 and others[0]["Type"] == "tmpfs"
                     and others[0]["Destination"] == "/tmp")
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            return False

    def _verifier_container(self, container: str, image: str, inputs: Path, argv: tuple[str, ...]) -> bool:
        format_ = "{{json .HostConfig}}\n{{json .Mounts}}\n{{json .Config}}\n{{json .Image}}"
        result = self._docker(("container", "inspect", "--format", format_, container), limit=65_536)
        if result.status != "EXITED" or result.exit_code != 0:
            return False
        try:
            host, mounts, config, actual_image = map(json.loads, result.stdout.splitlines())
            expected = {
                "NetworkMode": "none", "ReadonlyRootfs": True, "Privileged": False, "PidMode": "",
                "IpcMode": "private", "Init": False, "Memory": 1_073_741_824, "MemorySwap": 1_073_741_824,
                "NanoCpus": 2_000_000_000, "PidsLimit": 64, "CapDrop": ["ALL"],
                "Tmpfs": {"/tmp": "rw,noexec,nosuid,nodev,size=64m,mode=1777"},
            }
            requested = host["Mounts"]
            return (
                actual_image == image and config["User"] == "65532:65532"
                and config["Entrypoint"] == [argv[0]] and config["Cmd"] == list(argv[1:])
                and all(host.get(key) == value for key, value in expected.items())
                and not any(host.get(key) for key in ("Binds", "Devices", "DeviceRequests", "CapAdd"))
                and set(host["SecurityOpt"]) in ({"no-new-privileges"}, {"no-new-privileges:true"})
                and host["LogConfig"]["Type"] == "none"
                and len(requested) == 1 and Path(requested[0]["Source"]) == inputs
                and requested[0]["Target"] == "/workspace" and requested[0]["Type"] == "bind"
                and requested[0]["ReadOnly"] is True and requested[0]["BindOptions"]["NonRecursive"] is True
                and len(workspace := [mount for mount in mounts if mount["Destination"] == "/workspace"]) == 1
                and workspace[0]["Type"] == "bind" and workspace[0]["RW"] is False
                and workspace[0]["Propagation"] == "rprivate"
                and all(mount["Destination"] == "/workspace"
                        or mount["Destination"] == "/tmp" and mount["Type"] == "tmpfs" for mount in mounts)
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            return False

    def _run(self, image, argv, timeout, limit, cancel, *, relay=None, owner=None, volume=None, readonly=False,
             synthetic_probe=False, seed=None, probe_workspace=False, inputs=None, progress=None):
        if cancel.is_set():
            return ProcessResult("INTERRUPTED", process_state="NOT_STARTED")
        run_id = owner if owner is not None else uuid.uuid4().hex
        if probe_workspace and (not synthetic_probe or volume is not None):
            raise DockerBoundaryError("Scratch probe workspace requires synthetic attachment")
        creation = self._creation(run_id, image, argv, interactive=relay is not None, volume=volume,
                                  readonly=readonly, probe_workspace=probe_workspace, inputs=inputs)
        if not self.discover():
            return ProcessResult("ERROR", detail="Docker Linux engine unavailable", process_state="NOT_STARTED")
        if not self._image_allowed(image):
            return ProcessResult("ERROR", detail="Provisioned local image missing or declares volumes",
                                 process_state="NOT_STARTED")
        directory = self.state / run_id
        directory.mkdir()
        record = directory / "lifecycle.json"
        self._store(record, {"run_id": run_id, "image": image, "state": "CREATING"})
        created = self._docker(creation, cancel=cancel)
        container = created.stdout.decode("ascii", "replace").strip()
        if created.status != "EXITED" or created.exit_code != 0 or not CONTAINER_ID.fullmatch(container):
            if relay is not None:
                self._write_diagnostics(directory, replace(created, detail="Docker create failed"), "unresolved")
            return ProcessResult("ERROR", detail=f"Container creation requires reconciliation ({run_id})",
                                 process_state="UNCERTAIN")
        self._store(record, {
            "run_id": run_id, "image": image, "container": container, "state": "STARTING",
            "transport_uncertain": relay is not None,
        })
        if not self._owned(run_id, container):
            failure = ProcessResult("ERROR", detail=f"Container ownership unverified ({run_id})",
                                    process_state="UNCERTAIN")
            if relay is not None:
                self._write_diagnostics(directory, failure, "unresolved")
            return failure
        result = None
        try:
            if volume is not None and not self._workspace_container(container, volume, readonly):
                result = ProcessResult("ERROR", detail="Effective container settings differ from approval",
                                       process_state="NOT_STARTED")
            elif inputs is not None and not self._verifier_container(container, image, inputs, argv):
                result = ProcessResult("ERROR", detail="Effective verifier settings differ from approval",
                                       process_state="NOT_STARTED")
            elif relay is None:
                result = self._docker(("container", "start", "--attach", container),
                                      timeout=timeout, limit=limit, cancel=cancel)
                if inputs is not None and result.status == "EXITED":
                    inspected = self._docker(("container", "inspect", "--format", "{{json .State}}", container))
                    try:
                        state = json.loads(inspected.stdout)
                        exited = (inspected.exit_code == 0 and state["Status"] == "exited"
                                  and state["ExitCode"] == result.exit_code and not state["OOMKilled"]
                                  and not state["Error"])
                    except (ValueError, KeyError, TypeError):
                        exited = False
                    if not exited:
                        result = replace(result, status="ERROR", detail="Verifier container exit unconfirmed")
            else:
                def revalidate() -> None:
                    if self.inference and relay.version == "openai-compatible":
                        role = relay.model.removeprefix("af-cloud-")
                        if self.inference.policy.route_identity(role) != relay:
                            raise RelayError("The approved cloud model or gateway policy changed")
                        return
                    if observe_identity(relay.endpoint, relay.model) != relay:
                        raise RelayError("The approved local model identity changed")

                inference = None
                if self.inference and seed is not None:
                    mode = json.loads(json.loads(seed)["prompt"])["mode"]
                    role = (relay.model.removeprefix("af-cloud-") if relay.version == "openai-compatible"
                            else "implementation" if mode == "initial" else mode)
                    inference = partial(self.inference.exchange, relay, role)
                result = supervise(
                    self._command(("container", "start", "--attach", "--interactive", container)),
                    self.state, relay.endpoint, relay.model, timeout=timeout, limit=limit, cancel=cancel,
                    revalidate=None if synthetic_probe else revalidate,
                    require_inference=volume is not None or synthetic_probe,
                    compact_events=volume is not None or synthetic_probe,
                    **({"seed": seed} if seed is not None else {}),
                    **({"progress": progress} if progress is not None else {}),
                    **({"inference": inference} if inference is not None else {}),
                )
        except (OSError, ValueError, RuntimeError) as exc:
            if relay is None:
                raise
            result = AttachedResult("ERROR", detail="Attached execution failed outside transport supervision",
                                    process_state="UNCERTAIN", failures=(describe_failure("docker.attach", exc),))
        finally:
            diagnostic_failure = None
            try:
                if relay is not None or inputs is not None:
                    self._write_diagnostics(directory, result, "pending")
            except OSError as exc:
                if relay is None:
                    raise
                diagnostic_failure = describe_failure("docker.write_diagnostics", exc)
            finally:
                cleanup_failure = None
                try:
                    removed = self._remove(run_id, container)
                except (OSError, DockerBoundaryError) as exc:
                    if relay is None:
                        raise
                    removed = False
                    cleanup_failure = describe_failure("docker.remove", exc)
            inference = getattr(result, "inference", {})
            known_transport = isinstance(result, AttachedResult) and result.upstream_state != "UNKNOWN"
            transport_uncertain = relay is not None and (
                result is None or result.process_state == "UNCERTAIN"
                or (result.upstream_state != "SETTLED" if known_transport else (
                    result.status != "EXITED" or inference.get("forwarded", 0) > inference.get("completed", 0)
                ))
            )
            if removed:
                try:
                    self._store(record, {
                        "run_id": run_id, "image": image, "container": container, "state": "REMOVED",
                        "transport_uncertain": transport_uncertain,
                    })
                except OSError as exc:
                    if relay is None:
                        raise
                    removed = False
                    cleanup_failure = describe_failure("docker.write_lifecycle", exc)
            if relay is not None or inputs is not None:
                try:
                    self._write_diagnostics(directory, result, "removed" if removed else "unresolved",
                                            cleanup_failure=cleanup_failure or diagnostic_failure)
                except OSError as exc:
                    if relay is None:
                        raise
                    diagnostic_failure = describe_failure("docker.write_diagnostics", exc)
        settled = removed and not transport_uncertain
        if diagnostic_failure and relay is not None:
            result = replace(result, status="ERROR", detail=result.detail or "Could not persist transport diagnostics")
            settled = False
        if settled and inputs is not None and result.process_state == "NOT_STARTED":
            return result
        return replace(result, process_state="COMPLETED" if settled else "UNCERTAIN",
                       detail=result.detail if settled else
                       f"{result.detail or 'Attached execution requires reconciliation'} ({run_id})")
