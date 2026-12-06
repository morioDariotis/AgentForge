import sys
from importlib import import_module
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
spec = import_module("agentforge.gate_spec")
portable = import_module("agentforge.portable")


def declaration(kind="command", required=True):
    kwargs = {"argv": ["authored", "--describe"]} if kind == "command" else {}
    return portable.GateSpec(id="verify", type=kind, required=required, **kwargs)


def fields(authored):
    return {
        "id": authored.id, "declaration_digest": spec.gate_digest(authored),
        "required": authored.required, "timeout": 1.0, "max_output": 1024,
    }


def test_exact_policy_and_definition_required(tmp_path):
    exe = Path(sys.executable).resolve()
    invocation = spec.Invocation(
        executable=str(exe), executable_digest=spec.file_digest(exe),
        arguments=("-c", "print('trusted fixture')"), cwd=".",
    )
    authored = declaration()
    gate = spec.CommandGate(**fields(authored), invocation=invocation)
    policy = spec.ExecutionPolicy(commands=(invocation,), max_timeout=1.0, max_output=1024)
    assert spec.authorize(authored, gate, policy, tmp_path) == tmp_path.resolve()
    assert spec.fingerprint(policy) == spec.fingerprint(type(policy).model_validate_json(policy.model_dump_json()))
    different = spec.CommandGate(**fields(authored), invocation=invocation.model_copy(update={"arguments": ("-V",)}))
    with pytest.raises(spec.GateError, match="Exact executable"):
        spec.authorize(authored, different, policy, tmp_path)
    with pytest.raises(spec.GateError, match="authored declaration"):
        spec.authorize(declaration(required=False), gate, policy, tmp_path)
    with pytest.raises(spec.GateError, match="limits"):
        spec.authorize(authored, gate, policy.model_copy(update={"max_output": 512}), tmp_path)


@pytest.mark.parametrize("path", ["../outside", "C:outside", "/absolute", "a\\b", "a//b", ".git/config", "a/CON", "a."])
def test_ambiguous_paths_are_rejected(path):
    with pytest.raises(spec.GateError):
        spec.relative_path(path)


def test_deterministic_predicate_validation(tmp_path):
    authored = declaration("file")
    policy = spec.ExecutionPolicy(max_timeout=2, max_output=2048)
    with pytest.raises(ValueError, match="digest"):
        spec.FileGate(**fields(authored), path="missing", predicate="sha256", max_bytes=1024)
    gate = spec.FileGate(**fields(authored), path="missing", predicate="absent", max_bytes=1024)
    assert spec.authorize(authored, gate, policy, tmp_path) == tmp_path
    with pytest.raises(FileNotFoundError):
        spec.authorize(authored, gate.model_copy(update={"path": "missing/leaf"}), policy, tmp_path)
    diff = declaration("diff", required=False)
    with pytest.raises(ValueError, match="Duplicate"):
        spec.DiffGate(**fields(diff), allowed_paths=("src", "src"))
    assert not spec.DiffGate(**fields(diff), allowed_paths=()).required
    manual = declaration("manual")
    assert spec.authorize(manual, spec.ManualGate(**fields(manual)), policy, tmp_path) == tmp_path
