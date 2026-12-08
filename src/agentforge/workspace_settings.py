"""Reviewed desktop defaults, separate from project and attempt authorization."""

import json
import os
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field

from .diagnostics import read_record, safe_text
from .docker_backend import DockerBackend, DockerBoundaryError
from .gate_spec import GateError, TrustedModel, file_digest, fingerprint
from .laboratory import model_connection
from .local_approval import Digest, ImageId
from .repository import _directory, _entry
from .runtime import Review

Version = Annotated[str, Field(pattern=r"^\d+\.\d+\.\d+$", max_length=24)]
ModelName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_./:-]{0,127}$")]


class Tool(TrustedModel):
    path: str
    digest: Digest

    @classmethod
    def inspect(cls, path: str):
        executable = Path(path)
        if not executable.is_absolute() or executable.resolve(strict=True) != executable:
            raise GateError("Select the canonical path of the installed executable.")
        if os.name == "nt" and executable.suffix.casefold() != ".exe":
            raise GateError("Select an installed Windows executable rather than a command script.")
        _directory(executable.parent)
        _entry(executable, directory=False)
        return cls(path=str(executable), digest=file_digest(executable))

    def check(self):
        if self != self.inspect(self.path):
            raise GateError("The installed executable changed. Review environment setup again.")


class CodingImage(TrustedModel):
    id: ImageId
    description: str
    opencode: Version
    binary_digest: Digest


class VerifierImage(TrustedModel):
    id: ImageId
    python: Version
    pytest: Version
    ruff: Version


class Environment(TrustedModel):
    git: Tool | None = None
    docker: Tool | None = None
    ollama: Tool | None = None
    ollama_version: str | None = None
    models: tuple[ModelName, ...] = ()
    coding: tuple[CodingImage, ...] = ()
    verifiers: tuple[VerifierImage, ...] = ()
    problems: tuple[str, ...] = ()


class DesktopSettings(TrustedModel):
    schema_version: Literal[1] = 1
    operator: Annotated[str, Field(min_length=1, max_length=120)]
    projects: str
    controls: str
    git: Tool
    docker: Tool
    ollama: Tool | None
    ollama_version: str
    coding: CodingImage
    verifier: VerifierImage | None = None
    chain: Annotated[tuple[ModelName, ...], Field(min_length=1, max_length=4)]

    def decision(self, purpose: str) -> Review:
        return Review(reviewer=self.operator, reference=f"desktop/{purpose}/{uuid4().hex}")

    def validate_paths(self):
        for path in (self.projects, self.controls):
            if not Path(path).is_absolute():
                raise GateError("Choose absolute local directories for projects and control state.")
            directory = Path(path)
            _directory(directory.parent)
            if _entry(directory, directory=True, missing=True):
                _directory(directory)
        if Path(self.controls).is_relative_to(self.projects) or Path(self.projects).is_relative_to(self.controls):
            raise GateError("Choose separate directories for experiment projects and their control state.")
        if any(Path(tool.path).is_relative_to(root) for tool in (self.git, self.docker, self.ollama) if tool
               for root in (self.projects, self.controls)):
            raise GateError("Keep installed executables outside the project and control-state directories.")
        if not self.operator.strip() or safe_text(self.operator, 120) != self.operator:
            raise GateError("Enter a display identity without credentials or control characters.")
        if len(set(self.chain)) != len(self.chain):
            raise GateError("List each default model once.")

    def check_tools(self):
        for name, tool in (("git", self.git), ("docker", self.docker), ("ollama", self.ollama)):
            if tool:
                tool.check()
            if tool and name == "git" and (
                _discover_tool(name) != tool or Path(shutil.which(name) or ".").resolve() != Path(tool.path)
            ):
                raise GateError("Git on PATH differs from the reviewed installation.")


class SettingsRecord(TrustedModel):
    settings: DesktopSettings
    digest: Digest
    decision: Review


class SettingsStore:
    def __init__(self, directory: Path):
        self.directory = directory
        self.path = directory / "workspace-settings.json"

    def load(self) -> SettingsRecord | None:
        if not self.path.exists():
            return None
        record = SettingsRecord.model_validate_json(json.dumps(read_record(self.path)))
        if fingerprint(record.settings) != record.digest:
            raise GateError("Saved environment review does not match the settings.")
        return record

    def save(self, settings: DesktopSettings, digest: str, decision: Review, discovered: Environment):
        if digest != fingerprint(settings) or decision.reviewer != settings.operator:
            raise GateError("Review the exact environment settings before saving.")
        settings.validate_paths()
        settings.check_tools()
        if ((settings.git, settings.docker, settings.ollama, settings.ollama_version)
                != (discovered.git, discovered.docker, discovered.ollama, discovered.ollama_version)
                or settings.coding not in discovered.coding
                or settings.verifier is not None and settings.verifier not in discovered.verifiers
                or not set(settings.chain) <= set(discovered.models)):
            raise GateError("Select only the exact detected tools, images and installed local models.")
        for path in (settings.projects, settings.controls):
            Path(path).mkdir(mode=0o700, exist_ok=True)
            _directory(Path(path))
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        record = SettingsRecord(settings=settings, digest=digest, decision=decision)
        DockerBackend._store(_directory(self.directory) / self.path.name, record.model_dump(mode="json"))
        return record


def _discover_tool(name):
    cwd = Path.cwd()
    for folder in os.get_exec_path():
        parent = Path(folder)
        if not parent.is_absolute() or parent == cwd or cwd != cwd.parent and parent.is_relative_to(cwd):
            continue
        path = shutil.which(str(parent / name))
        if path:
            return Tool.inspect(str(Path(path).resolve(strict=True)))
    return None


def _verifier_records(directory: Path, images: set[str]):
    if not directory.exists():
        return ()
    verifiers = {}
    for path in sorted(_directory(directory).glob("build-*/toolchain.json"))[-64:]:
        try:
            row = read_record(path)
            if row.get("image") in images:
                python, pytest, ruff = row["actual"]
                result = VerifierImage(id=row["image"], python=python, pytest=pytest, ruff=ruff)
                if result.id in verifiers and verifiers[result.id] != result:
                    verifiers[result.id] = None
                else:
                    verifiers[result.id] = result
        except (OSError, KeyError, TypeError, ValueError):
            continue
    return tuple(value for value in verifiers.values() if value is not None)


def discover_environment(state: Path) -> Environment:
    """Run local read-only inventory. Verifier versions come from existing offline provisioning evidence."""
    problems = []
    tools = {}
    for name in ("git", "docker", "ollama"):
        try:
            tools[name] = _discover_tool(name)
        except (ValueError, OSError):
            tools[name] = None
        if name != "ollama" and tools[name] is None:
            problems.append(f"Install or restore {name} on PATH, then check the environment again.")
    inventory = model_connection(True)
    if inventory.problem or not inventory.models:
        problems.append("No usable Ollama model inventory. Check the existing loopback service.")
    models = tuple(dict.fromkeys(model.name for model in inventory.models
                                 if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:-]{0,127}", model.name)))
    images, coding = set(), []
    if tools["docker"]:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="inventory-", dir=_directory(state)) as scratch:
            backend = DockerBackend(Path(tools["docker"].path), Path(scratch))
            found = backend._docker(("image", "ls", "--no-trunc", "--format", "{{.ID}}\t{{.Repository}}:{{.Tag}}"),
                                    limit=65_536)
            if found.status == "EXITED" and found.exit_code == 0:
                for line in found.stdout.decode("utf-8", "replace").splitlines()[:128]:
                    image, _, tag = line.partition("\t")
                    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image) or image in images:
                        continue
                    images.add(image)
                    try:
                        version, digest = backend.toolchain(image)
                        if backend.supports_workspace_bundle(image):
                            coding.append(CodingImage(id=image, description=safe_text(tag, 100) or "Local image",
                                                      opencode=version, binary_digest=digest))
                    except (DockerBoundaryError, TypeError, ValueError):
                        continue
            else:
                problems.append("The local Docker Desktop Linux inventory is unavailable.")
    verifiers = _verifier_records(state.parent / "AF04Verifier", images)
    verifier_ids = {item.id for item in verifiers}
    coding = [item for item in coding if item.id not in verifier_ids]
    if not coding:
        problems.append("No local coding image with supported OpenCode and workspace metadata was found.")
    return Environment(**tools, ollama_version=inventory.version, models=models, coding=tuple(coding),
                       verifiers=verifiers, problems=tuple(problems))
