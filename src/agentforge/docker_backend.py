"""Restricted Docker lifecycle primitives for disposable fixture execution."""

import json
import os
import re
import uuid
from dataclasses import replace
from pathlib import Path
from threading import Event

from .gate_engine import LocalExecutor, ProcessResult
from .local_model_identity import LocalIdentity, observe_identity
from .local_transport import supervise
from .ollama_relay import RelayError

ENGINE = "npipe:////./pipe/docker_engine"
OWNER = "org.agentforge.fixture"
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
RUN_ID = re.compile(r"[0-9a-f]{32}")


class DockerBoundaryError(ValueError):
    """The isolated fixture cannot be run or safely reconciled."""


class DockerBackend:
    """Windows-hosted backend with an offline Linux container boundary."""

    def __init__(self, executable: Path, state: Path, executor=None):
        if not executable.is_absolute() or not state.is_absolute():
            raise DockerBoundaryError("Docker executable and trusted state require absolute paths")
        self.executable = executable
        self.state = state
        self.executor = executor or LocalExecutor()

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

    @staticmethod
    def _name(run_id: str) -> str:
        if not RUN_ID.fullmatch(run_id):
            raise DockerBoundaryError("Invalid owned run identifier")
        return "agentforge-" + run_id

    def _creation(self, run_id: str, image: str, argv: tuple[str, ...], *, interactive=False) -> tuple[str, ...]:
        if not IMAGE_ID.fullmatch(image):
            raise DockerBoundaryError("Use an explicitly provisioned local image ID")
        if not argv or not argv[0].startswith("/"):
            raise DockerBoundaryError("Use an absolute container tool path")
        return (
            "create", "--name", self._name(run_id), "--label", f"{OWNER}={run_id}",
            *(("--interactive",) if interactive else ()),
            "--pull", "never", "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--user", "65532:65532",
            "--cpus", "2", "--memory", "1g", "--memory-swap", "1g", "--pids-limit", "64",
            "--log-driver", "none", "--init",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777",
            "--workdir", "/tmp", "--entrypoint", argv[0], image, *argv[1:],
        )

    @staticmethod
    def _store(record: Path, payload: dict) -> None:
        temporary = record.with_suffix(f".{uuid.uuid4().hex}.tmp")
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(record)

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
        return not payload.get("transport_uncertain", False)

    def run_offline(self, image: str, argv: tuple[str, ...], timeout: float, limit: int, cancel: Event) -> ProcessResult:
        return self._run(image, argv, timeout, limit, cancel)

    def run_attached(
        self, image: str, argv: tuple[str, ...], timeout: float, limit: int, cancel: Event, *,
        identity: LocalIdentity,
    ) -> ProcessResult:
        return self._run(image, argv, timeout, limit, cancel, relay=identity)

    def _run(self, image, argv, timeout, limit, cancel, *, relay=None) -> ProcessResult:
        if cancel.is_set():
            return ProcessResult("INTERRUPTED", process_state="NOT_STARTED")
        run_id = uuid.uuid4().hex
        creation = self._creation(run_id, image, argv, interactive=relay is not None)
        if not self.discover():
            return ProcessResult("ERROR", detail="Docker Linux engine unavailable", process_state="NOT_STARTED")
        inspected = self._docker(("image", "inspect", "--format", "{{json .Config.Volumes}}", image))
        if inspected.status != "EXITED" or inspected.exit_code != 0 or inspected.stdout.strip() not in (b"null", b"{}"):
            return ProcessResult("ERROR", detail="Provisioned local image missing or declares volumes",
                                 process_state="NOT_STARTED")
        directory = self.state / run_id
        directory.mkdir()
        record = directory / "lifecycle.json"
        self._store(record, {"run_id": run_id, "image": image, "state": "CREATING"})
        created = self._docker(creation, cancel=cancel)
        container = created.stdout.decode("ascii", "replace").strip()
        if created.status != "EXITED" or created.exit_code != 0 or not CONTAINER_ID.fullmatch(container):
            return ProcessResult("ERROR", detail=f"Container creation requires reconciliation ({run_id})",
                                 process_state="UNCERTAIN")
        self._store(record, {
            "run_id": run_id, "image": image, "container": container, "state": "STARTING",
            "transport_uncertain": relay is not None,
        })
        if not self._owned(run_id, container):
            return ProcessResult("ERROR", detail=f"Container ownership unverified ({run_id})",
                                 process_state="UNCERTAIN")
        result = None
        try:
            if relay is None:
                result = self._docker(("container", "start", "--attach", container),
                                      timeout=timeout, limit=limit, cancel=cancel)
            else:
                def revalidate() -> None:
                    if observe_identity(relay.endpoint, relay.model) != relay:
                        raise RelayError("The approved local model identity changed")

                result = supervise(
                    self._command(("container", "start", "--attach", "--interactive", container)),
                    self.state, relay.endpoint, relay.model, timeout=timeout, limit=limit, cancel=cancel,
                    revalidate=revalidate,
                )
        finally:
            removed = self._remove(run_id, container)
            transport_uncertain = relay is not None and (
                result is None or result.status != "EXITED" or result.process_state == "UNCERTAIN"
            )
            if removed:
                self._store(record, {
                    "run_id": run_id, "image": image, "container": container, "state": "REMOVED",
                    "transport_uncertain": transport_uncertain,
                })
        settled = removed and not transport_uncertain
        return replace(result, process_state="COMPLETED" if settled else "UNCERTAIN",
                       detail=result.detail if settled else f"Attached execution requires reconciliation ({run_id})")
