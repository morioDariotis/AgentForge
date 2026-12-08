"""Trusted gate definitions, independent of authored portable declarations."""

import hashlib
import json
import os
import re
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .portable import GateSpec, Identifier
from .repository import _directory, _entry
from .runtime import Digest, gate_digest


class GateError(ValueError):
    pass


def relative_path(value: str, *, root: bool = False) -> str:
    if root and value == ".":
        return value
    parts = value.split("/")
    if any(
        not part or part in (".", "..") or part.casefold() == ".git"
        or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
        or any(char in '\\:*?"<>|' or ord(char) < 32 or ord(char) == 127 for char in part)
        for part in parts
    ):
        raise GateError(f"Unsafe or ambiguous relative path: {value!r}")
    return value


def inside(root: Path, path: str, *, directory: bool, missing: bool = False) -> Path:
    relative_path(path, root=directory)
    target = root / path
    # Validate ancestors before observing the leaf. An absent parent is not a
    # verified absence predicate because it cannot be distinguished from escape.
    _directory(target if directory else target.parent)
    _entry(target, directory=directory, missing=missing)
    return target


def path_matches(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def canonical_bytes(model: BaseModel) -> bytes:
    return json.dumps(
        model.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")


def fingerprint(model: BaseModel) -> str:
    return hashlib.sha256(canonical_bytes(model)).hexdigest()


class TrustedModel(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", allow_inf_nan=False)


OutputLimit = Annotated[int, Field(gt=0, le=1_048_576)]
Timeout = Annotated[float, Field(gt=0, le=3600)]


class Definition(TrustedModel):
    id: Identifier
    declaration_digest: Digest
    required: bool
    timeout: Timeout
    max_output: OutputLimit


class Invocation(TrustedModel):
    executable: str
    executable_digest: Digest
    arguments: tuple[str, ...]
    cwd: str

    @model_validator(mode="after")
    def check_invocation(self):
        executable = Path(self.executable)
        if not executable.is_absolute() or "\0" in self.executable:
            raise GateError("Trusted executable must be an absolute path")
        if os.name == "nt" and executable.suffix.casefold() != ".exe":
            raise GateError("Windows gates require a native executable")
        if any("\0" in item for item in self.arguments):
            raise GateError("Arguments cannot contain NULs")
        relative_path(self.cwd, root=True)
        return self


Version = Annotated[str, StringConstraints(pattern=r"^[0-9]+(?:\.[0-9]+){1,3}$", max_length=24)]


class IsolatedInvocation(TrustedModel):
    """A pinned, offline command with an explicit read-only input projection."""

    image: Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
    docker_digest: Digest
    boundary: Literal["docker-verifier-v1"] = "docker-verifier-v1"
    python: Version
    tool: Literal["pytest", "ruff"]
    tool_version: Version
    inputs: Annotated[tuple[str, ...], Field(min_length=1, max_length=128)]
    targets: Annotated[tuple[str, ...], Field(min_length=1, max_length=32)]
    trusted_tests: tuple[str, ...] = ()
    import_roots: tuple[str, ...] = ()
    required_tests: Annotated[tuple[str, ...], Field(max_length=64)] = ()

    @model_validator(mode="after")
    def check_projection(self):
        for paths in (self.inputs, self.targets, self.trusted_tests, self.import_roots):
            if len(set(paths)) != len(paths):
                raise GateError("Duplicate verifier path")
            for path in paths:
                relative_path(path)
                if any(not part[0].isalnum() and part[0] != "_" for part in path.split("/")):
                    raise GateError("Verifier paths must use visible source and test paths")
        if any(path not in self.inputs for path in (*self.targets, *self.trusted_tests)):
            raise GateError("Verifier targets and trusted tests must identify selected files")
        if self.tool == "pytest":
            if set(self.targets) != set(self.trusted_tests) or any(
                not name.endswith(".py") or name.rsplit("/", 1)[-1] == "conftest.py" for name in self.targets
            ):
                raise GateError("Pytest requires explicitly selected, trusted test files")
            nodes = self.required_tests
            if (not nodes or len(set(nodes)) != len(nodes) or self.import_roots
                    or {node.partition("::")[0] for node in nodes} != set(self.targets)
                    or any(len(node) > 240 or not re.fullmatch(
                        r"(?a)[\w./-]+(?:::[\w]+)+(?:\[[\w.-]+\])?", node,
                    ) for node in nodes)):
                raise GateError("Pytest requires an exact node inventory and subprocess-based trusted tests")
        elif self.trusted_tests or self.import_roots or self.required_tests:
            raise GateError("Ruff has no test or import-path options")
        return self


class CommandGate(Definition):
    kind: Literal["command"] = "command"
    invocation: Invocation | IsolatedInvocation


class FileGate(Definition):
    kind: Literal["file"] = "file"
    path: str
    predicate: Literal["sha256", "absent"]
    sha256: Digest | None = None
    max_bytes: Annotated[int, Field(gt=0, le=16_777_216)]

    @model_validator(mode="after")
    def check_predicate(self):
        relative_path(self.path)
        if (self.predicate == "sha256") != (self.sha256 is not None):
            raise GateError("File digest is required only for the sha256 predicate")
        return self


class DiffGate(Definition):
    kind: Literal["diff"] = "diff"
    allowed_paths: tuple[str, ...]

    @model_validator(mode="after")
    def check_paths(self):
        for path in self.allowed_paths:
            relative_path(path)
        if len(set(self.allowed_paths)) != len(self.allowed_paths):
            raise GateError("Duplicate diff path prefix")
        return self


class ManualGate(Definition):
    kind: Literal["manual"] = "manual"


TrustedGate = CommandGate | FileGate | DiffGate | ManualGate


class ExecutionPolicy(TrustedModel):
    commands: tuple[Invocation | IsolatedInvocation, ...] = ()
    max_timeout: Timeout
    max_output: OutputLimit


def authorize(declaration: GateSpec, gate: TrustedGate, policy: ExecutionPolicy, worktree: Path) -> Path:
    """Return canonical cwd after matching the separate trusted definition and policy."""
    root = _directory(worktree)
    if (gate.id, gate.kind, gate.required, gate.declaration_digest) != (
        declaration.id, declaration.type, declaration.required, gate_digest(declaration),
    ):
        raise GateError("Trusted gate does not match the authored declaration")
    if gate.timeout > policy.max_timeout or gate.max_output > policy.max_output:
        raise GateError("Gate limits exceed the approved policy")
    if isinstance(gate, CommandGate):
        spec = gate.invocation
        if spec not in policy.commands:
            raise GateError("Exact executable, arguments and working directory require approval")
        if isinstance(spec, IsolatedInvocation):
            return root
        executable = Path(spec.executable)
        _directory(executable.parent)
        _entry(executable, directory=False)
        if executable.resolve(strict=True) != executable or executable.is_relative_to(root):
            raise GateError("Trusted executable must be canonical and outside the candidate")
        if file_digest(executable) != spec.executable_digest:
            raise GateError("Trusted executable digest changed")
        return inside(root, spec.cwd, directory=True)
    if isinstance(gate, FileGate):
        inside(root, gate.path, directory=False, missing=True)
    return root
