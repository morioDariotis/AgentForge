"""AF05 version-one directory packages. Import reads data only."""

import ast
import hashlib
import json
import os
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from .gate_engine import redact
from .gate_spec import GateError, IsolatedInvocation, TrustedModel
from .local_approval import Digest, GitSha
from .portable import GateSpec, PortablePlan
from .repository import _directory, _entry
from .workspace_bundle import paths_checked
from .worktree import _PROTECTED, Change, Worktrees

MAX_FILES = 96
MAX_BYTES = 524_288
MAX_MEMBER = 65_536
MAX_DOC = 2_048
MAX_TASKS = 24
ID = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")]
Title = Annotated[str, Field(min_length=1, max_length=160)]


class Manifest(TrustedModel):
    schema_version: Literal[1]
    package_id: ID
    name: Title
    version: ID
    repository: Title
    baseline: GitSha
    integration: Literal["local-result-branch"]
    files: dict[str, Digest]


class FileCheck(TrustedModel):
    id: ID
    kind: Literal["file"]
    path: str
    text: Annotated[str, Field(max_length=8192)]

    def declaration(self):
        return GateSpec(id=self.id, type="file")


class CommandCheck(TrustedModel):
    id: ID
    kind: Literal["pytest", "ruff"]
    inputs: tuple[str, ...]
    targets: tuple[str, ...]
    required_tests: tuple[str, ...] = ()

    def invocation(self, image, docker_digest, python, version):
        return IsolatedInvocation(image=image, docker_digest=docker_digest, python=python, tool=self.kind,
                                  tool_version=version, inputs=self.inputs, targets=self.targets,
                                  trusted_tests=self.targets if self.kind == "pytest" else (),
                                  required_tests=self.required_tests)

    def declaration(self):
        return GateSpec(id=self.id, type="command", argv=[self.kind])


Check = Annotated[FileCheck | CommandCheck, Field(discriminator="kind")]


class TaskInputs(TrustedModel):
    reads: tuple[str, ...] = ()
    gates: Annotated[tuple[Check, ...], Field(min_length=1, max_length=6)]


class GateInventory(TrustedModel):
    tasks: dict[ID, TaskInputs]
    final: Annotated[tuple[Check, ...], Field(min_length=1, max_length=6)]


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise GateError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _json(raw):
    return json.dumps(json.loads(raw, object_pairs_hook=_unique), ensure_ascii=False, allow_nan=False)


def scan(root: Path) -> dict[str, bytes]:
    root = _directory(root)
    pending = [root]
    files = {}
    entries = []
    total = 0
    while pending:
        directory = pending.pop()
        _directory(directory)
        for item in directory.iterdir():
            path = item.relative_to(root).as_posix()
            entries.append(path)
            if len(entries) > 2 * MAX_FILES:
                raise GateError("Development package has too many filesystem entries")
            info = _entry(item, directory=None)
            if stat.S_ISDIR(info.st_mode):
                pending.append(item)
                continue
            if len(files) >= MAX_FILES or info.st_nlink != 1 or info.st_size > MAX_MEMBER:
                raise GateError(f"Unsupported development package member: {path}")
            with item.open("rb") as stream:
                opened = os.fstat(stream.fileno())
                current = _entry(item, directory=False)
                if (opened.st_dev, opened.st_ino, current.st_ino) != (info.st_dev, info.st_ino, info.st_ino):
                    raise GateError(f"Development package member changed before reading: {path}")
                data = stream.read(MAX_MEMBER + 1)
            current = _entry(item, directory=False)
            if len(data) != info.st_size or (current.st_ino, current.st_mtime_ns) != (info.st_ino, info.st_mtime_ns):
                raise GateError(f"Development package member changed during import: {path}")
            total += len(data)
            if total > MAX_BYTES:
                raise GateError("Development package exceeds its total byte limit")
            files[path] = data
    if any(path not in files and not any(name.startswith(path + "/") for name in files) for path in entries):
        raise GateError("Empty package directories are unsupported")
    paths_checked(files)
    return files


@dataclass(frozen=True)
class DevelopmentPackage:
    manifest: Manifest
    plan: PortablePlan
    inventory: GateInventory
    files: dict[str, bytes]
    digest: str
    order: tuple[str, ...]


def _checks(checks, fixtures, eligible):
    if len({item.id for item in checks}) != len(checks):
        raise GateError("Duplicate gate ID in one gate inventory")
    for item in checks:
        if isinstance(item, FileCheck):
            paths_checked((item.path,))
            if item.path not in eligible:
                raise GateError("A file gate must identify an exact task or cumulative path")
        else:
            paths_checked(item.inputs)
            if set(item.inputs) - eligible - fixtures:
                raise GateError("Command verifier inputs must be exact source files or approved package fixtures")
            if item.kind == "pytest" and not set(item.targets) <= fixtures:
                raise GateError("Pytest targets must be package-supplied protected fixtures")
            item.invocation("sha256:" + "0" * 64, "0" * 64, "3.12.16", "1.0")


def parse(files: dict[str, bytes]) -> DevelopmentPackage:
    required = {"manifest.toml", "plan.json", "gates.json", "ARCHITECTURE.md", "ACCEPTANCE.md"}
    if required - files.keys():
        raise GateError("Missing development package members: " + ", ".join(sorted(required - files.keys())))
    data = tomllib.loads(files["manifest.toml"].decode("utf-8"))
    if type(data.get("schema_version")) is not int:
        raise GateError("Package schema_version must be integer 1")
    manifest = Manifest.model_validate_json(json.dumps(data))
    paths_checked(manifest.files)
    hashes = {path: hashlib.sha256(data).hexdigest() for path, data in files.items() if path != "manifest.toml"}
    if manifest.files != hashes:
        raise GateError("Package file inventory or SHA-256 digest differs from the manifest")
    plan = PortablePlan.from_json(_json(files["plan.json"]))
    inventory = GateInventory.model_validate_json(_json(files["gates.json"]))
    order = tuple(plan.dependency_order())
    if not 1 <= len(order) <= MAX_TASKS or set(order) != set(inventory.tasks):
        raise GateError("The package tasks and gate inventory must match and fit the task bound")
    fixtures = {name for name in files if name.startswith("verification/")}
    if any(not name.endswith(".py") or name.rsplit("/", 1)[-1] in ("conftest.py", "__init__.py") for name in fixtures):
        raise GateError("Only explicitly selected Python test fixtures are supported")
    for path in fixtures:
        try:
            ast.parse(files[path].decode("utf-8"), filename=path)
        except (SyntaxError, UnicodeError) as exc:
            raise GateError(f"Trusted verification fixture is not valid UTF-8 Python: {path}") from exc
    cumulative = set()
    by_id = {task.id: task for task in plan.tasks}
    for index, name in enumerate(order):
        task = by_id[name]
        if (task.depends_on != list(order[index - 1:index]) or not task.required
                or task.spec != f"tasks/{task.id}.md"):
            raise GateError("Package tasks must form one required linear chain with exact task document references")
        inputs = inventory.tasks[name]
        paths_checked((*task.scope, *(path for path in inputs.reads if path not in task.scope)))
        paths_checked(inputs.reads)
        if len(set(task.scope) | set(inputs.reads)) > 120 or len(json.dumps(task.model_dump()).encode()) > 8192:
            raise GateError("Task exceeds the supported worker projection or prompt metadata bound")
        Worktrees._scope(tuple(Change("M", path) for path in task.scope), tuple(task.scope),
                         (*_PROTECTED, "verification", "af-package"))
        eligible = set(task.scope) | set(inputs.reads) | cumulative
        _checks(inputs.gates, fixtures, eligible)
        if task.gates != [item.declaration() for item in inputs.gates]:
            raise GateError("Task gate definitions must match the portable plan declarations")
        cumulative.update(task.scope)
        required.add(task.spec)
    for path in required - {"manifest.toml", "plan.json", "gates.json"}:
        data = files.get(path, b"")
        text = data.decode("utf-8")
        if not text.strip() or len(data) > MAX_DOC or redact(text) != text:
            raise GateError(f"Required document is missing, invalid, or exceeds {MAX_DOC} bytes: {path}")
    if set(files) != required | fixtures:
        raise GateError("Package contains files outside its supported document and fixture inventory")
    approved_fixture_inputs = {path for check in (*inventory.final, *(gate for item in inventory.tasks.values()
                                                                      for gate in item.gates))
                               if isinstance(check, CommandCheck) for path in check.inputs}
    if not fixtures <= approved_fixture_inputs:
        raise GateError("Every package verification file must be an explicit command input")
    _checks(inventory.final, fixtures, cumulative | set().union(*(set(row.reads) for row in inventory.tasks.values())))
    if len(cumulative) > 24:
        raise GateError("Package exceeds the 24 distinct cumulative writable file limit")
    paths_checked(sorted(cumulative | {path for row in inventory.tasks.values() for path in row.reads} | fixtures))
    digest = hashlib.sha256(json.dumps({**hashes, "manifest.toml": hashlib.sha256(files["manifest.toml"]).hexdigest()},
                                      sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return DevelopmentPackage(manifest, plan, inventory, files, digest, order)


def load_package(root: Path) -> DevelopmentPackage:
    return parse(scan(root))


def seal_bytes(files, *, repository, baseline, identifier, name, version):
    if "manifest.toml" in files:
        raise GateError("The package already has a manifest. Seal a new reviewed draft directory.")
    header = {"package_id": identifier, "name": name, "version": version, "repository": repository,
              "baseline": baseline, "integration": "local-result-branch"}
    lines = ["schema_version = 1", *(f"{key} = {json.dumps(value, ensure_ascii=False)}"
                                      for key, value in header.items()), "", "[files]"]
    lines.extend(f'{json.dumps(key)} = "{hashlib.sha256(data).hexdigest()}"' for key, data in sorted(files.items()))
    return parse({**files, "manifest.toml": ("\n".join(lines) + "\n").encode()})
