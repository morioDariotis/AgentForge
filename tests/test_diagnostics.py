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


def test_http_status_survives_persisted_diagnostics(tmp_path):
    docker = import_module("agentforge.docker_backend")
    backend = docker.DockerBackend(tmp_path / "docker.exe", tmp_path)
    raw = (event({"data": {"statusCode": 429, "message": "Provider rejected request",
                           "headers": {"Authorization": "private-value"}}})
           + event(None) + event({"status": True, "message": "Authorization: Basic private"})
           + event({"message": "x" * 800}) + event({"message": "y" * 9000})
           + b"AF03_EVENT bad\nAF03_EVENT incomplete")
    result = transport.AttachedResult("EXITED", 1, stderr=raw, process_state="COMPLETED")
    backend._write_diagnostics(tmp_path, result, "removed")
    record = (tmp_path / "execution.json").read_text(encoding="utf-8")
    assert "private-value" not in record and "AF03_EVENT" not in record
    public = diagnostics.public_diagnostics(diagnostics.read_record(tmp_path / "execution.json"))
    assert public["provider_errors"][0]["http_status"] == 429
    assert "http_status" not in public["provider_errors"][2]
    assert public["provider_errors"][1]["capture"] == "missing"
    assert public["provider_errors"][3]["capture"] == "truncated"
    assert all(public["capture"][key] == 1 for key in ("malformed", "oversized", "truncated"))


def test_bridge_and_provider_records_exclude_arbitrary_provider_data(tmp_path):
    docker = import_module("agentforge.docker_backend")
    writer = docker.DockerBackend(tmp_path / "docker.exe", tmp_path)
    raw = (event({"data": {"message": "sensitive material with no key-shaped pattern", "providerID": "other-provider",
                           "statusCode": 401}, "code": "some-private-code"})
           + b'AF05_BRIDGE {"event":"route_rejected","status":403,"url":"https://example.test/private"}\n'
             b'AF05_BRIDGE {"event":"client_disconnected","sequence":2}\n'
             b'AF05_BRIDGE {"event":"bridge_exited_early","exit":23}\nAF03_PROVIDER_EXIT 1\n')
    writer._write_diagnostics(tmp_path, transport.AttachedResult("EXITED", 1, stderr=raw, process_state="COMPLETED"),
                              "removed")
    record = (tmp_path / "execution.json").read_text(encoding="utf-8")
    assert not any(token in record for token in ("sensitive material", "example.test", "other-provider", "private-code"))
    public = diagnostics.public_diagnostics(json.loads(record))
    assert public["provider_errors"] == [{"type": "error", "capture": "captured", "http_status": 401,
                                         "routing": "unexpected-provider",
                                         "message": "Provider reported an unclassified error"}]
    assert public["bridge_events"] == [{"event": "client_disconnected", "sequence": 2},
                                       {"event": "bridge_exited_early", "exit": 23}]


def test_bare_provider_refusal_is_not_a_recoverable_connection_proof():
    raw = event({"message": "ECONNREFUSED: Unable to connect"}) + b"AF03_PROVIDER_EXIT 1\n"
    result = transport.AttachedResult(
        "EXITED", 1, stderr=raw, process_state="COMPLETED", upstream_state="SETTLED", upstream_finished=4,
        pipe_cleanup=dict.fromkeys(transport.PIPE_NAMES, "closed"), inference={"forwarded": 4, "completed": 4},
    )
    errors, _, _, code = diagnostics.attached_events(raw)
    assert diagnostics.provider_connection_fault(result, errors, [], code) is None
