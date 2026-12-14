"""Operator commands for validating and running one authorized local package."""

import hashlib
import json
import math
import signal
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from .development_package import GateInventory, Manifest, load_package, parse, scan
from .development_session import SessionFiles, make_preview
from .docker_backend import DockerBackend
from .gate_engine import redact
from .gate_spec import GateError, fingerprint
from .laboratory import desktop_state
from .local_transport import DIAGNOSTIC_WIRE_BYTES
from .native_limits import (
    MAX_BATCH,
    MAX_TOOL_CALLS,
    MAX_TURNS,
    OUTPUT_TOKENS,
    RESPONSE_BYTES,
    request_budget,
)
from .native_tools import TOOL_BYTES
from .repository import _directory, _entry, inspect_repository
from .runtime import Review, RuntimeStore
from .session_runner import execute_session
from .workspace_settings import SettingsStore


def seal_package(root, source, identifier, name, version):
    files = scan(root)
    if "manifest.toml" in files:
        raise GateError("The package already has a manifest. Seal a new reviewed draft directory.")
    observed = inspect_repository(source)
    if not observed.valid or observed.error or observed.dirty is not False or Path(observed.git_root) != source:
        raise GateError("Sealing requires the clean top level of the intended source repository")
    header = {"package_id": identifier, "name": name, "version": version, "repository": source.name,
              "baseline": observed.head, "integration": "local-result-branch"}
    lines = ["schema_version = 1", *(f"{key} = {json.dumps(value, ensure_ascii=False)}"
                                      for key, value in header.items()), "", "[files]"]
    lines.extend(f'{json.dumps(key)} = "{hashlib.sha256(data).hexdigest()}"' for key, data in sorted(files.items()))
    files["manifest.toml"] = ("\n".join(lines) + "\n").encode()
    package = parse(files)
    with (_directory(root) / "manifest.toml").open("xb") as file:
        file.write(files["manifest.toml"])
    return package


def _state(path, *, create=False):
    root = (path or desktop_state().parent / "AF05").absolute()
    if ".." in root.parts:
        raise GateError("Choose a canonical local session directory without parent traversal")
    if create and not root.exists():
        parent = next(folder for folder in root.parents if folder.exists())
        _directory(parent)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return _directory(root)


def _display(preview, package):
    print(f"Session {preview.id} · {package.manifest.name} {package.manifest.version}")
    print(f"Source {preview.source} at {preview.baseline}\nPackage SHA-256 {preview.package_digest}")
    print(f"Review all package files at the specified directory before approving. Tasks: {len(package.order)}")
    print(f"Time budget {preview.max_seconds} s · {preview.attempt_seconds} s per worker · offline gates")
    print(f"Each generated file is limited to {preview.write_bytes} bytes. Infrastructure policy: {preview.infrastructure}.")
    if preview.infrastructure in ("retry-settled-once", "retry-provider-and-pipe"):
        print("One replacement launch is allowed after a verified settled host pipe-close fault."
              " It uses the same model and starting snapshot, with a separate retry budget.")
    if preview.infrastructure in ("retry-provider", "retry-provider-and-pipe"):
        print("Provider recovery allows one replacement per task and at most two per session after"
              " a proven settled local connection failure. The exact model and starting snapshot remain bound.")
    if preview.native_image:
        print(f"Executor native {preview.native_image.version} · {preview.coding_image} · {preview.native_image.digest}")
        print(f"Native limits · {MAX_TURNS} requests · {OUTPUT_TOKENS} output tokens per request · "
              f"{RESPONSE_BYTES} response bytes · {TOOL_BYTES} tool response bytes · "
              f"{MAX_BATCH} calls per response · {MAX_TOOL_CALLS} call slots per attempt")
    else:
        print(f"Executor OpenCode {preview.settings.coding.opencode} · {preview.coding_image}")
    print(f"Diagnostic limits · {DIAGNOSTIC_WIRE_BYTES} wire bytes · {preview.output_bytes} compact bytes")
    if preview.settings.verifier:
        print(f"Verifier image {preview.settings.verifier.id}")
    for worker in preview.workers:
        print(f"  {worker.identity.model} · {worker.attempts} attempts per task · {worker.identity.digest}")
        if preview.native_image:
            print(f"    Native request and conversation limit {request_budget(worker.identity.context_length)} bytes")
    for boundary in preview.source_limits:
        row = package.inventory.tasks[boundary.task]
        print(f"  {boundary.task} · write {', '.join(boundary.writes)}")
        print(f"    Read {', '.join(boundary.reads)} · gates {', '.join(item.id for item in row.gates)}")
    print("Final gates " + ", ".join(item.id for item in package.inventory.final))
    for name in sorted(name for name in package.files if name.startswith("verification/")):
        print(f"  Executable verifier fixture {name} · {package.manifest.files[name]}")
    print("One approval covers automatic local workers, isolated verification, repair and local result refs.")
    print("Source checkout stays untouched. Final product acceptance is separate.")
    print(f"Session approval SHA-256 {fingerprint(preview)}", flush=True)


def _execute(files, *, resume=False):
    cancel = Event()
    previous = signal.signal(signal.SIGINT, lambda *_: cancel.set())
    try:
        progress = execute_session(files, resume=resume, cancel=cancel, emit=lambda line: print(line, flush=True))
    finally:
        signal.signal(signal.SIGINT, previous)
    print(f"{progress.outcome} · {progress.reason}\nSession directory {files.root}")
    return 0 if progress.outcome == "SUCCESS" else 3


def run_sessions(args):
    if args.command == "package":
        if args.package_command == "schema":
            print(json.dumps({"manifest": Manifest.model_json_schema(), "gates": GateInventory.model_json_schema()},
                             indent=2))
            return 0
        if args.package_command == "seal":
            package = seal_package(args.path, _directory(args.source), args.id, args.name, args.version)
        else:
            package = load_package(args.path)
        print(f"VALID · {package.manifest.package_id} · {len(package.order)} tasks · SHA-256 {package.digest}")
        return 0
    if args.command == "run":
        chosen = SettingsStore(args.settings_state or desktop_state()).load()
        if chosen is None:
            raise GateError("Review local environment settings in AgentForge before starting a session")
        if not math.isfinite(args.max_hours) or not 1 / 60 <= args.max_hours <= 24:
            raise GateError("Session budget must be between one minute and 24 hours")
        package = load_package(args.package)
        source = _directory(args.run_repo or args.repo)
        root = (args.state or desktop_state().parent / "AF05").absolute()
        if root.is_relative_to(source) or source.is_relative_to(root):
            raise GateError("AF05 session storage must be outside and separate from the source repository")
        root = _state(root, create=True)
        attempts = tuple(int(item) for item in args.attempts.split(",")) if args.attempts else None
        with TemporaryDirectory(prefix="probe-", dir=root) as scratch:
            backend = DockerBackend(Path(chosen.settings.docker.path), Path(scratch))
            preview = make_preview(source, package, chosen.settings, backend, max_seconds=round(args.max_hours * 3600),
                                   attempt_seconds=args.attempt_seconds, attempts=attempts,
                                   infrastructure=args.infrastructure, executor=args.executor, native_image=args.native_image)
        print(f"Package directory {_directory(args.package)}")
        _display(preview, package)
        if args.preview_only:
            return 0
        if not args.unattended or not sys.stdin.isatty():
            raise GateError("Use --unattended in a terminal to approve once, or resume an already approved session")
        try:
            approval = input("Type the approval SHA-256 after reviewing the package and verifier code: ").strip()
        except EOFError as exc:
            raise GateError("No approval was entered") from exc
        if approval != fingerprint(preview):
            raise GateError("Exact session approval was declined or did not match")
        if SettingsStore(args.settings_state or desktop_state()).load() != chosen:
            raise GateError("Reviewed environment settings changed during approval")
        files = SessionFiles(root, preview.id)
        files.authorize(preview, load_package(args.package), fingerprint(preview),
                        Review(reviewer=chosen.settings.operator, reference=f"session-{preview.id}"))
        print(f"Authorized session {preview.id}", flush=True)
        return _execute(files)
    files = SessionFiles(_state(args.state), args.session)
    authorization, _, progress = files.reopen()
    if args.session_command == "resume":
        return _execute(files, resume=True)
    if args.session_command == "cancel":
        if progress.outcome not in ("SUCCESS", "PARTIAL_SUCCESS", "CANCELLED", "BUDGET_EXHAUSTED"):
            marker = files.root / "cancel"
            try:
                with marker.open("x", encoding="ascii") as file:
                    file.write(fingerprint(authorization) + "\n")
            except FileExistsError:
                _entry(marker, directory=False)
            print("Cancellation requested. Verify stopped ownership with session status.")
        else:
            print(f"Session already settled · {progress.outcome}")
        return 0
    if args.session_command == "report":
        report = files.root / "report.md"
        info = _entry(report, directory=False, missing=True)
        if info and info.st_size <= 1_048_576 and info.st_nlink == 1:
            print(redact(report.read_text(encoding="utf-8")), end="")
            return 0
    print(f"{authorization.preview.id} · {progress.outcome} · {progress.reason}")
    print(f"Deadline {authorization.deadline.isoformat()}")
    if progress.preparation:
        store = files.root / "runtime.sqlite"
        if _entry(store, directory=False, missing=True):
            view = RuntimeStore(store).view()
            print("\n".join(f"{key} · {row.state}" for key, row in view.tasks.items()))
    return 0
