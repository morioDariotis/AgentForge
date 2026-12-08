import json
from importlib import import_module

import pytest

pytest.importorskip("pydantic")
probe = import_module("agentforge.opencode_tool_probe")


def test_synthetic_catalog_records_only_tool_names():
    tools = [{"type": "function", "function": {"name": name, "parameters": {"secret": "ignored"}}}
             for name in ("write", "edit")]
    assert probe.catalog({"model": probe.MODEL, "tools": tools, "messages": ["ignored"]}) == ("edit", "write")
    with pytest.raises(ValueError, match="Duplicate"):
        probe.catalog({"model": probe.MODEL, "tools": [tools[0], tools[0]]})
    with pytest.raises(ValueError, match="unexpected model"):
        probe.catalog({"model": "other", "tools": tools})


@pytest.mark.parametrize("stream", [False, True])
def test_synthetic_completion_never_requests_tool_execution(stream):
    kind, body = probe.response(stream)
    if stream:
        assert kind == "text/event-stream" and body.endswith(b"data: [DONE]\n\n")
        chunks = [json.loads(line[6:]) for line in body.splitlines() if line.startswith(b"data: {")]
        assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    else:
        assert kind == "application/json" and json.loads(body)["choices"][0]["finish_reason"] == "stop"
    assert b"tool_calls" not in body
