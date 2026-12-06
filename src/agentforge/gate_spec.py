"""Trusted gate definitions, independent of authored portable declarations."""

import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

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


class CommandGate(Definition):
    kind: Literal["command"] = "command"
    invocation: Invocation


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
    commands: tuple[Invocation, ...] = ()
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
