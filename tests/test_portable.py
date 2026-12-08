import json
import subprocess
import tomllib
from copy import deepcopy
from importlib import import_module
from pathlib import Path

import pytest

from agentforge.plan import load_plan, validate_plan
from agentforge.repository import initialize_repository

ValidationError = pytest.importorskip("pydantic").ValidationError
portable = import_module("agentforge.portable")
ROOT = Path(__file__).resolve().parents[1]


def task(id_, depends_on=()):
    return {
        "id": id_,
        "milestone": "M",
        "title": f"Task {id_}",
        "objective": "Verify the portable structure",
        "spec": "docs/spec.md#example",
        "depends_on": list(depends_on),
        "scope": ["docs"],
        "acceptance": ["Human verifies the result"],
    }


@pytest.fixture
def diamond():
    return {
        "schema_version": 1,
        "revision": 3,
        "milestones": [{"id": "M", "decomposition": "drafted", "acceptance": "Review all tasks"}],
        "tasks": [task("D", ["B", "C"]), task("C", ["A"]), task("A"), task("B", ["A"])],
    }


def test_current_project_and_plan_are_compatible():
    raw_config = tomllib.loads((ROOT / ".agentforge/project.toml").read_text(encoding="utf-8"))
    config = portable.ProjectConfig.model_validate(raw_config)
    assert config.policy.allow_remote_writes is False
    assert portable.ProjectConfig.from_json(config.to_json()) == config
    path = ROOT / config.plan
    typed = portable.PortablePlan.from_json(path.read_text(encoding="utf-8"))
    legacy = load_plan(path)
    assert typed.revision == legacy["revision"] == 2
    assert len(typed.milestones) == 5 and len(typed.tasks) == 21
    assert typed.dependency_order() == validate_plan(legacy)
    for raw, item in zip(legacy["milestones"], typed.milestones, strict=True):
        assert item.model_dump(exclude_unset=True) == raw
    for raw, item in zip(legacy["tasks"], typed.tasks, strict=True):
        assert item.model_dump(exclude_unset=True) == raw
    assert portable.PortablePlan.from_json(typed.to_json()) == typed


def test_generated_onboarding_documents(tmp_path):
    subprocess.run(["git", "-C", str(tmp_path), "init", "-b", "fixture"], check=True, capture_output=True)
    assert initialize_repository(tmp_path, confirmed=True) == "initialized"
    config_path = tmp_path / ".agentforge/project.toml"
    config = portable.ProjectConfig.model_validate(tomllib.loads(config_path.read_text(encoding="utf-8")))
    typed = portable.PortablePlan.from_json((tmp_path / config.plan).read_text(encoding="utf-8"))
    assert typed.revision == 1
    assert typed.dependency_order() == ["START.01"]
    assert typed.tasks[0].gates == []


@pytest.mark.parametrize(
    "override",
    [
        {"schema_version": True}, {"project_id": 1}, {"plan": "../plan.json"},
        {"plan": "C:plan.json"}, {"policy": {"allow_network": "false"}},
    ],
)
def test_project_configuration_is_strict(override):
    payload = {"schema_version": 1, "project_id": "project", "plan": ".agentforge/plan.json"}
    with pytest.raises(ValidationError):
        portable.ProjectConfig.model_validate(payload | override)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", 2), ("schema_version", True), ("schema_version", 1.0),
        ("schema_version", "1"), ("revision", 0), ("revision", -1),
        ("revision", True), ("revision", 1.0), ("revision", "3"),
    ],
)
def test_version_and_revision_are_strict(diamond, field, value):
    diamond[field] = value
    with pytest.raises(ValidationError, match=field):
        portable.PortablePlan.model_validate(diamond)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", 1), ("id", "invalid id"), ("milestone", ["M"]), ("objective", " "),
        ("spec", None), ("scope", []), ("acceptance", "text"), ("depends_on", [1]),
        ("required", "true"), ("readiness", "ACCEPTED"), ("gates", {}),
    ],
)
def test_task_fields_are_strict(diamond, field, value):
    diamond["tasks"][0][field] = value
    with pytest.raises(ValidationError, match=field):
        portable.PortablePlan.model_validate(diamond)


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("duplicate_milestone", "duplicate milestone"), ("duplicate_task", "duplicate task"),
        ("unknown_milestone", "Unknown milestone"), ("missing_dependency", "Missing dependency"),
        ("duplicate_dependency", "Duplicate dependency"), ("self", "Dependency cycle"),
        ("direct_cycle", "Dependency cycle"), ("indirect_cycle", "Dependency cycle"),
    ],
)
def test_invalid_graphs_are_rejected(diamond, case, message):
    tasks = diamond["tasks"]
    if case == "duplicate_milestone":
        diamond["milestones"] *= 2
    elif case == "duplicate_task":
        tasks.append(deepcopy(tasks[0]))
    elif case == "unknown_milestone":
        tasks[0]["milestone"] = "missing"
    elif case == "missing_dependency":
        tasks[0]["depends_on"] = ["missing"]
    elif case == "duplicate_dependency":
        tasks[0]["depends_on"] = ["B", "B"]
    elif case == "self":
        tasks[0]["depends_on"] = ["D"]
    elif case == "direct_cycle":
        tasks[3]["depends_on"] = ["D"]
    else:
        tasks[2]["depends_on"] = ["D"]
    with pytest.raises(ValidationError, match=message):
        portable.PortablePlan.model_validate(diamond)


def test_branching_and_diamond_order_is_deterministic(diamond):
    diamond["tasks"].append(task("E", ["A"]))
    expected = ["A", "B", "C", "E", "D"]
    assert portable.PortablePlan.model_validate(diamond).dependency_order() == expected
    diamond["tasks"].reverse()
    diamond["tasks"][-1]["depends_on"].reverse()
    assert portable.PortablePlan.model_validate(diamond).dependency_order() == expected


def test_optional_metadata_and_extensions_round_trip(diamond):
    diamond["extensions"] = {"vendor.example": {"nested": [True, None, 1, 0.5]}}
    diamond["tasks"][0].update(
        required=False,
        readiness="SPECIFIED",
        extensions={"vendor.example": {"note": "draft"}},
        gates=[{"id": "verify", "type": "command", "argv": ["python", "-m", "pytest"],
                "cwd": ".", "timeout_seconds": 30, "revision": 2}],
    )
    untouched = deepcopy(diamond)
    plan = portable.PortablePlan.model_validate(diamond)
    exported = plan.to_json()
    assert portable.PortablePlan.from_json(exported) == plan
    assert portable.PortablePlan.from_json(exported).to_json() == exported
    assert diamond == untouched
    parsed = json.loads(exported)
    assert parsed["revision"] == 3
    assert parsed["extensions"] == diamond["extensions"]
    assert parsed["milestones"][0]["decomposition"] == "drafted"
    assert parsed["tasks"][0]["depends_on"] == ["B", "C"]
    assert parsed["tasks"][0]["acceptance"] == diamond["tasks"][0]["acceptance"]
    assert parsed["tasks"][0]["required"] is False
    assert parsed["tasks"][0]["readiness"] == "SPECIFIED"
    assert parsed["tasks"][0]["gates"][0]["argv"] == ["python", "-m", "pytest"]
    assert parsed["tasks"][1]["gates"] == []


def test_snapshot_isolated_from_nested_edits(diamond):
    plan = portable.PortablePlan.model_validate(diamond)
    plan.extensions["local"] = {"notes": ["original"]}
    snapshot = portable.PlanSnapshot(plan)
    plan.extensions["local"]["notes"].append("source edit")
    plan.tasks[0].depends_on.clear()
    view = snapshot.to_plan()
    view.extensions["local"]["notes"].append("view edit")
    view.tasks[0].depends_on.clear()
    assert snapshot.to_plan().extensions == {"local": {"notes": ["original"]}}
    assert snapshot.to_plan().tasks[0].depends_on == ["B", "C"]
    with pytest.raises(AttributeError):
        snapshot._json = "{}"
    plan.tasks[0].depends_on.append("missing")
    with pytest.raises(ValidationError, match="Missing dependency"):
        plan.to_json()


def test_unknown_fields_fail_at_each_level(diamond):
    for node in (diamond, diamond["milestones"][0], diamond["tasks"][0]):
        node["execution_state"] = "READY"
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            portable.PortablePlan.model_validate(diamond)
        del node["execution_state"]


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ('{"schema_version":1,"schema_version":1}', "Duplicate JSON key"),
        ('{"extensions":{"vendor":{"a":1,"a":2}}}', "Duplicate JSON key"),
        ('{"revision":NaN}', "Invalid JSON number"),
        ('{"revision":', "Expecting value"),
    ],
)
def test_ambiguous_and_malformed_json_is_rejected(source, message):
    with pytest.raises(ValueError, match=message):
        portable.PortablePlan.from_json(source)


def test_extension_numbers_must_be_finite(diamond):
    diamond["extensions"] = {"vendor": [float("inf")]}
    with pytest.raises(ValidationError, match="finite number"):
        portable.PortablePlan.model_validate(diamond)


@pytest.mark.parametrize(
    "gate",
    [
        {"id": "g", "type": "command"},
        {"id": "g", "type": "command", "argv": "python -m pytest"},
        {"id": "g", "type": "command", "argv": [""]},
        {"id": "g", "type": "command", "argv": ["python"], "cwd": "../outside"},
        {"id": "g", "type": "manual", "argv": ["python"]},
        {"id": "g", "type": "manual", "required": "false"},
    ],
)
def test_malformed_gate_specs(gate):
    with pytest.raises(ValidationError):
        portable.GateSpec.model_validate(gate)


def test_duplicate_gate_ids_are_rejected(diamond):
    diamond["tasks"][0]["gates"] = [{"id": "g", "type": "manual"}] * 2
    with pytest.raises(ValidationError, match="Duplicate gate"):
        portable.PortablePlan.model_validate(diamond)


def test_json_schema_for_both_documents():
    plan = portable.PortablePlan.model_json_schema()
    config = portable.ProjectConfig.model_json_schema()
    assert plan == portable.PortablePlan.model_json_schema()
    assert config == portable.ProjectConfig.model_json_schema()
    assert plan["additionalProperties"] is False
    assert plan["properties"]["schema_version"]["const"] == 1
    assert plan["properties"]["revision"]["exclusiveMinimum"] == 0
    assert "gates" in plan["$defs"]["Task"]["properties"]
    assert set(config["required"]) == {"schema_version", "project_id", "plan"}
    assert json.loads(json.dumps(plan)) == plan
