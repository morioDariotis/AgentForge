import json
from importlib import import_module
from threading import Event

import pytest

pytest.importorskip("pydantic")
deepseek = import_module("agentforge.deepseek_probe")
inference = import_module("agentforge.inference")
relay = import_module("agentforge.ollama_relay")


@pytest.mark.parametrize("fault", [None, "wrong-model", "reasoning"])
def test_flash_probe_with_deepseek_response_shapes(fault):
    observed = []
    usage = {"prompt_tokens": 40, "completion_tokens": 8, "total_tokens": 48}

    def upstream(host, port, path, body, *, authorization, start, write, **_):
        assert (host, port, path, authorization) == ("api.deepseek.com", 443, "/chat/completions", "fixture-key")
        request = json.loads(body)
        assert request["model"] == "deepseek-flash" and request["thinking"] == {"type": "disabled"}
        assert request["max_tokens"] == 256 and "max_completion_tokens" not in request
        assert all("reasoning_content" not in row for row in request["messages"])
        observed.append(request)
        model = "unexpected" if fault == "wrong-model" else request["model"]
        if len(observed) == 1:
            assert not request["stream"] and "stream_options" not in request
            message = {"role": "assistant", "content": '{"probe":"ready"}'}
            if fault == "reasoning":
                message["reasoning_content"] = "Unexpected"
            start("application/json")
            write(json.dumps({"model": model, "choices": [{"message": message, "finish_reason": "stop"}],
                              "usage": usage}).encode())
            return
        assert request["stream_options"] == {"include_usage": True}
        if len(observed) == 2:
            events = [
                ({"tool_calls": [{"index": 0, "id": "call_probe", "type": "function",
                                  "function": {"name": "read_marker", "arguments": "{"}}]}, None),
                ({"tool_calls": [{"index": 0, "function": {"arguments": "}"}}]}, None),
                ({}, "tool_calls"),
            ]
        else:
            assert [row["role"] for row in request["messages"]] == ["user", "assistant", "tool"]
            call, = request["messages"][1]["tool_calls"]
            assert call["id"] == request["messages"][2]["tool_call_id"] == "call_probe"
            assert request["messages"][2]["content"] == deepseek.MARKER
            events = [({"content": deepseek.MARKER}, None), ({}, "stop")]
        start("text/event-stream")
        for delta, reason in events:
            row = {"model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
                   "usage": usage if reason else None}
            write(b"data: " + json.dumps(row).encode() + b"\n\n")
        write(b"data: [DONE]\n\n")

    session = inference.InferenceSession(deepseek.policy(300_000, 1_200_000), "fixture-key", send_cloud=upstream)
    if fault:
        with pytest.raises(relay.RelayError):
            deepseek.probe(session, Event())
        assert len(observed) == 1
        assert session.ledger.summary()["requests"][0]["state"] == "usage_unknown"
    else:
        deepseek.probe(session, Event())
        rows = session.ledger.summary()["requests"]
        assert len(rows) == len(observed) == 3
        assert [row["charged_tokens"] for row in rows] == [48] * 3
        with pytest.raises(relay.RelayError, match="cannot cover"):
            deepseek.probe(session, Event())
        assert len(observed) == 3


@pytest.mark.parametrize("change", [{"protocol": None}, {"model": "deepseek-v4-pro"},
                                   {"token_field": "max_completion_tokens"}])
def test_official_endpoint_requires_exact_non_thinking_profile(change):
    configured = deepseek.policy(300_000, 1_200_000)
    invalid = configured.model_dump(mode="json")
    invalid["paid"][0].update(change)
    with pytest.raises(ValueError, match="DeepSeek"):
        inference.InferencePolicy.model_validate_json(json.dumps(invalid))
