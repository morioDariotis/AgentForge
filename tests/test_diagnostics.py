import base64
import json
from importlib import import_module

import pytest

pytest.importorskip("pydantic")
diagnostics = import_module("agentforge.diagnostics")
transport = import_module("agentforge.local_transport")


def event(error):
    return b"AF03_EVENT " + base64.b64encode(json.dumps({"type": "error", "error": error}).encode()) + b"\n"


def test_unnamed_provider_failure_and_transport_completed():
    raw = event(None) + b"AF03_PROVIDER_EXIT 1\n"
    errors, counters, _, provider_exit = diagnostics.attached_events(raw)
    assert errors == [{"type": "error", "capture": "missing"}]
    assert not any(counters.values())
    result = transport.AttachedResult("EXITED", 1, stderr=raw, process_state="COMPLETED", inference={"completed": 5})
    assert diagnostics.failure_category(result, errors, provider_exit) == "provider"


def test_bounded_diagnostic_extraction_and_read_only_export():
    raw = (event({"data": {"message": "Provider rejected tool selection", "headers": {"Authorization": "hidden"}}})
           + event({"message": "Authorization: Basic private"})
           + event({"message": "x" * 800}) + event({"message": "y" * 9000})
           + b"AF03_EVENT invalid\nAF03_EVENT incomplete")
    errors, counters, _, _ = diagnostics.attached_events(raw)
    assert errors[0]["message"] == "Provider rejected tool selection"
    assert errors[1]["message"] == "[withheld]"
    assert errors[2]["capture"] == "truncated" and len(errors[2]["message"]) == 320
    assert counters["malformed"] == counters["oversized"] == counters["truncated"] == 1
    report = diagnostics.public_diagnostics({"provider_errors": errors, "stderr": "raw request body"})
    assert not any(word in json.dumps(report) for word in ("hidden", "Basic private", "raw request body"))
