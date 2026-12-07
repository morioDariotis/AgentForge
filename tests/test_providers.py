from importlib import import_module
from threading import Event

import pytest

pytest.importorskip("pydantic")
providers = import_module("agentforge.providers")
agents = import_module("agentforge.agents")


@pytest.mark.parametrize("endpoint", ["https://127.0.0.1:11434", "http://example.org:11434",
                                      "http://127.0.0.1:11434/v1", "http://127.0.0.1:11434/?query=1"])
def test_ollama_rejects_nonapproved_endpoint(endpoint):
    with pytest.raises(ValueError):
        providers.loopback(endpoint)


def test_provider_output_is_structured_and_usage_is_optional():
    rows = []
    events = agents.EventSink(1024, rows.append)
    result = providers.ProcessResult(
        "EXITED", 0, stdout=b'{"type":"text","part":{"text":"hello"}}\n'
        b'{"type":"step_finish","part":{"tokens":{"input":2,"output":3}}}\n'
        b'{"type":"step_finish","part":{"tokens":{"input":4,"output":5}}}\n',
        process_state="COMPLETED",
    )
    observed = providers.normalize("opencode", result, 1024, events)
    assert observed.outcome == "EXITED" and observed.usage.input_tokens == 6
    assert observed.usage.output_tokens == 8 and observed.usage.cost_microunits is None
    assert rows[0].text == "hello"
    malformed = providers.ProcessResult("EXITED", 0, stdout=b"PASS", process_state="COMPLETED")
    assert providers.normalize("opencode", malformed, 1024, events).outcome == "MALFORMED"


def test_verified_launcher_is_required_and_no_unapproved_probe_runs():
    result = providers.probe_ollama("http://127.0.0.1:11434")
    assert result.problem == "Loopback approval required" and result.version is None
    outcome = providers.run_contained("opencode", None, None, None, lambda _: None, Event())
    assert outcome.outcome == "BLOCKED_EXTERNAL" and outcome.process == "not_started"
