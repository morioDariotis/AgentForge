from importlib import import_module
from threading import Event

import pytest

pytest.importorskip("pydantic")
lab = import_module("agentforge.laboratory")
spec = import_module("agentforge.gate_spec")


def test_fake_model_and_agent_experiments(tmp_path):
    identity = lab.LocalIdentity(endpoint=lab.ENDPOINT, model="fixture", digest="a" * 64, version="fixture",
                                 size=1, context_length=4096)
    calls = []

    def chat(preview, _):
        calls.append(preview.id)
        return "A controlled answer", {"input": 3, "output": None}

    experiments = lab.Laboratory(tmp_path, identify=lambda *_: identity, chat=chat,
                                 smoke=lambda: {"gate_outcomes": ["FAIL", "PASS"]})
    preview = experiments.preview("fixture", "A standalone question")
    assert not calls and not experiments.history()
    with pytest.raises(spec.GateError, match="exact"):
        experiments.run(preview, "wrong", Event())
    report, response = experiments.run(preview, spec.fingerprint(preview), Event())
    assert response == "A controlled answer" and report["usage"] == {"input": 3, "output": None}
    with pytest.raises(spec.GateError, match="consumed"):
        experiments.run(preview, spec.fingerprint(preview), Event())
    assert len(calls) == 1
    assert experiments.agent_smoke()["gate_outcomes"] == ["FAIL", "PASS"]
    assert len(lab.Laboratory(tmp_path).history()) == 2
    assert "A standalone question" not in repr(experiments.history())
    assert "A controlled answer" not in repr(experiments.history())
