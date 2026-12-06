"""Typed portable documents for installations with the core extra."""

import json
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    model_validator,
)

from .plan import validate_plan

Identifier = Annotated[str, StringConstraints(pattern=r"^\S+$")]
Text = Annotated[str, StringConstraints(pattern=r"\S")]
PositiveInteger = Annotated[int, Field(gt=0)]
Readiness = Literal["DRAFT", "SPECIFIED", "APPROVED"]


def _version_one(value: object) -> object:
    if type(value) is not int or value != 1:
        raise ValueError("Expected integer schema version 1")
    return value


def _relative_path(value: object) -> object:
    if isinstance(value, str):
        path = PureWindowsPath(value)
        if path.anchor or ".." in path.parts or ":" in value or "\0" in value:
            raise ValueError("Expected a relative path inside the project")
    return value


SchemaVersion = Annotated[Literal[1], BeforeValidator(_version_one)]
RelativePath = Annotated[Text, BeforeValidator(_relative_path)]


def _unique_keys(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON number: {value}")


class PortableModel(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", allow_inf_nan=False, validate_assignment=True,
    )

    extensions: dict[Identifier, JsonValue] = Field(default_factory=dict)

    @classmethod
    def from_json(cls, source: str) -> Self:
        data = json.loads(source, object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)
        return cls.model_validate(data)

    def to_json(self) -> str:
        # Revalidate before export to catch edits inside mutable lists and mappings.
        data = self.model_dump(warnings="error")
        validated = type(self).model_validate(data)
        return json.dumps(
            validated.model_dump(), ensure_ascii=True,
            sort_keys=True, allow_nan=False, separators=(",", ":"),
        )


class ProjectPolicy(PortableModel):
    max_parallel: PositiveInteger | None = None
    allow_remote_writes: bool | None = None
    allow_paid_api: bool | None = None
    allow_network: bool | None = None
    require_human_for_plan_changes: bool | None = None


class ProjectConfig(PortableModel):
    schema_version: SchemaVersion
    project_id: Identifier
    plan: RelativePath
    instructions: RelativePath | None = None
    policy: ProjectPolicy | None = None


class GateSpec(PortableModel):
    id: Identifier
    type: Literal["command", "file", "diff", "manual"]
    required: bool = True
    argv: list[str] | None = None
    cwd: RelativePath | None = None
    timeout_seconds: PositiveInteger | None = None
    expected: Text | None = None
    scope: list[Text] | None = None
    revision: PositiveInteger = 1

    @model_validator(mode="after")
    def check_argv(self) -> Self:
        if self.type == "command":
            if not self.argv or not self.argv[0].strip() or any("\0" in arg for arg in self.argv):
                raise ValueError("Command gates require argv with an executable and no NULs")
        elif self.argv is not None:
            raise ValueError("Only command gates can declare argv")
        return self


class Milestone(PortableModel):
    id: Identifier
    title: Text | None = None
    decomposition: Text | None = None
    acceptance: Text | None = None


class Task(PortableModel):
    id: Identifier
    milestone: Identifier
    title: Text
    objective: Text
    spec: Text
    depends_on: list[Identifier]
    acceptance: list[Text] = Field(min_length=1)
    scope: list[Text] = Field(min_length=1)
    required: bool = True
    readiness: Readiness | None = None
    gates: list[GateSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_gates(self) -> Self:
        if len({gate.id for gate in self.gates}) != len(self.gates):
            raise ValueError("Duplicate gate ID in task")
        return self


class PortablePlan(PortableModel):
    schema_version: SchemaVersion
    revision: PositiveInteger
    milestones: list[Milestone] = Field(min_length=1)
    tasks: list[Task] = Field(min_length=1)

    @model_validator(mode="after")
    def check_graph(self) -> Self:
        self.dependency_order()
        return self

    def dependency_order(self) -> list[str]:
        """Return dependency order using the bootstrap's v1 DAG rules."""
        return validate_plan(self.model_dump())


@dataclass(frozen=True, slots=True, init=False)
class PlanSnapshot:
    """Canonical JSON backed by immutable text, with fresh typed views on demand."""

    _json: str

    def __init__(self, plan: PortablePlan):
        object.__setattr__(self, "_json", plan.to_json())

    def to_json(self) -> str:
        return self._json

    def to_plan(self) -> PortablePlan:
        return PortablePlan.from_json(self._json)
