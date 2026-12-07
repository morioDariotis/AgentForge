"""Desktop-only preparation and execution of the synthetic local provider smoke."""

import argparse
import base64
import hashlib
import json
import subprocess
import sys
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

from .agent_smoke import SMOKE_BYTES, verify_stopped_export
from .agents import EventSink
from .docker_backend import DockerBackend, DockerBoundaryError
from .gate_spec import fingerprint
from .local_approval import LocalPreparation, consume
from .local_model_identity import observe_identity
from .providers import normalize

ENDPOINT = "http://127.0.0.1:11434"
MODEL = "qwen3.5:9b"
PROMPT = (
    "In the empty synthetic workspace, create only result.txt. It must contain this Python source, "
    "with LF line endings and a final newline:\n" + SMOKE_BYTES.decode("ascii")
)
POLICY = {
    "workspace": "Owned 8 MiB tmpfs-backed Docker volume",
    "network": "none",
    "inference": "Host relay to exact local model",
    "host_mounts": 0, "cpus": 2, "memory_bytes": 1073741824, "pids": 64,
}


def _policy_digest() -> str:
    digest = hashlib.sha256(json.dumps(POLICY, sort_keys=True).encode())
    directory = Path(__file__).parent
    for name in (
        "local_smoke.py", "docker_backend.py", "docker_workspace.py", "agent_smoke.py",
        "local_model_identity.py", "local_transport.py", "ollama_relay.py", "container_bridge.py",
    ):
        digest.update((directory / name).read_bytes())
    return digest.hexdigest()


def _git(source: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(source), *args], text=True, timeout=10, stderr=subprocess.PIPE,
    ).strip()


def prepare(backend: DockerBackend, image: str) -> dict:
    if not backend.discover():
        raise DockerBoundaryError("Docker Desktop Linux engine unavailable")
    version, digest = backend.toolchain(image)
    model = observe_identity(ENDPOINT, MODEL)
    run_id = uuid.uuid4().hex
    workspace = backend.state / "requests" / run_id
    source = workspace / "source"
    source.mkdir(parents=True)
    hooks = workspace / "disabled-hooks"
    hooks.mkdir()
    _git(source, "init", "-b", "fixture")
    _git(source, "-c", f"core.hooksPath={hooks}", "-c", "user.name=Fixture",
         "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
         "commit", "--allow-empty", "-m", "Synthetic local smoke")
    baseline = _git(source, "rev-parse", "HEAD")
    prepared = LocalPreparation(
        run_id=run_id, baseline=baseline, image=image, opencode_version=version, toolchain_digest=digest,
        model=model, prompt=PROMPT, context_digest=hashlib.sha256(PROMPT.encode()).hexdigest(),
        policy_digest=_policy_digest(),
        timeout=300, output_bytes=65_536, expires=datetime.now(UTC) + timedelta(minutes=30),
    )
    backend._store(workspace / "prepare.json", prepared.model_dump(mode="json"))
    return {
        "request": prepared.model_dump(mode="json"), "approval": fingerprint(prepared),
        "source": str(source), "context": "Empty synthetic baseline and the displayed prompt only",
        "capabilities": POLICY, "probes": "Pending execution",
    }


def execute(backend: DockerBackend, run_id: str, approval: str, cancel: Event) -> dict:
    backend._name(run_id)
    workspace = backend.state / "requests" / run_id
    prepared = LocalPreparation.model_validate_json((workspace / "prepare.json").read_bytes())
    if (prepared.run_id != run_id or prepared.prompt != PROMPT or prepared.policy_digest != _policy_digest()
            or prepared.context_digest != hashlib.sha256(PROMPT.encode()).hexdigest()):
        raise DockerBoundaryError("Prepared synthetic scope or context changed")
    if fingerprint(prepared) != approval:
        raise DockerBoundaryError("Approval does not match the preview")
    source = workspace / "source"
    if (
        _git(source, "rev-parse", "HEAD") != prepared.baseline
        or _git(source, "ls-tree", "-r", "--name-only", prepared.baseline)
        or _git(source, "status", "--porcelain", "--untracked-files=all")
    ):
        raise DockerBoundaryError("Synthetic baseline is no longer clean and empty")
    if backend.toolchain(prepared.image) != (prepared.opencode_version, prepared.toolchain_digest):
        raise DockerBoundaryError("Approved build identity changed")
    if observe_identity(ENDPOINT, MODEL) != prepared.model:
        raise DockerBoundaryError("Approved model identity changed")
    consume(backend.state, prepared, approval)

    def persist(observation, archive) -> dict:
        events = []
        rows = [base64.b64decode(line.removeprefix(b"AF03_EVENT "), validate=True)
                for line in observation.stderr.splitlines() if line.startswith(b"AF03_EVENT ")]
        provider = normalize(
            "opencode", replace(observation, stdout=b"\n".join(rows), stderr=b""),
            prepared.output_bytes, EventSink(prepared.output_bytes, events.append),
        )
        evaluation = verify_stopped_export(
            workspace, source, prepared.baseline, run_id, observation, archive, expected=SMOKE_BYTES,
        )
        evaluation["provider_output_digest"] = hashlib.sha256(observation.stderr).hexdigest()
        evaluation["provider"] = provider.model_dump(mode="json")
        evaluation["events"] = [event.model_dump(mode="json") for event in events]
        evaluation["approval"] = approval
        backend._store(workspace / "result.json", evaluation)
        return evaluation

    return backend.run_workspace(
        run_id, prepared.image, ("/usr/local/bin/python", "/opt/agentforge/run_opencode.py",
                                  prepared.model.model, prepared.prompt, str(min(prepared.model.context_length, 8192))),
        identity=prepared.model, timeout=prepared.timeout, limit=prepared.output_bytes, cancel=cancel, persist=persist,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("Preflight", "Prepare", "Execute", "Recover"))
    parser.add_argument("--docker", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--image", default="")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--approval", default="")
    args = parser.parse_args(argv)
    args.state.mkdir(parents=True, exist_ok=True)
    backend = DockerBackend(args.docker, args.state)
    try:
        if args.action == "Preflight":
            result = {"linux_engine": backend.discover()}
            status = 0 if result["linux_engine"] else 3
        elif args.action == "Prepare":
            result, status = prepare(backend, args.image), 0
        elif args.action == "Recover":
            reconciled = backend.recover_workspace(args.run_id)
            result, status = {"reconciled": reconciled}, 0 if reconciled else 3
        else:
            result = execute(backend, args.run_id, args.approval, Event())
            status = 0 if (result["evidence"]["gate"] == "PASS" and result["resources_removed"]
                           and result["evidence"]["provider"]["outcome"] == "EXITED") else 3
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"AF03 {args.action} failed: {exc}", file=sys.stderr)
        return 3
    print(json.dumps(result, indent=2))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
