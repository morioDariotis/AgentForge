import json
from importlib import import_module
from threading import Event

import pytest

pytest.importorskip("pydantic")
relay = import_module("agentforge.ollama_relay")
MODEL = "qwen3.5:9b"
BODY = b'{"model":"qwen3.5:9b","messages":[{"role":"user","content":"fixture"}],"stream":true}'


@pytest.mark.parametrize("reasoning_field", ["reasoning_content", "reasoning", "reasoning_text"])
def test_multiturn_tool_history_normalizes_text_reasoning(reasoning_field):
    messages = [
        {"role": "user", "content": "fixture"},
        {"role": "assistant", "content": None, reasoning_field: "thinking", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_1", "content": "result"},
        {"role": "assistant", "content": "finished"},
    ]
    raw = json.dumps({"model": MODEL, "messages": messages}).encode()
    result = json.loads(relay.validate_request("POST", relay.CHAT_PATH, raw, MODEL))["messages"]
    assert result[1]["reasoning_content"] == "thinking"
    assert result[1]["tool_calls"] == messages[1]["tool_calls"]
    assert result[2:] == messages[2:]
    if reasoning_field != "reasoning_content":
        assert reasoning_field not in result[1]


def test_unknown_message_structure_reports_only_bounded_metadata():
    message = {"role": "assistant", "content": "private text", "reasoning_details": [{"text": "private thought"}],
               "invalid name\nlogging": {"password": "private credential"}}
    raw = json.dumps({"model": MODEL, "messages": [message]}).encode()
    with pytest.raises(relay.RelayError) as error:
        relay.validate_request("POST", relay.CHAT_PATH, raw, MODEL)
    assert str(error.value) == (
        "Message 0 role=assistant rule=message_fields fields=<invalid-field>:object,reasoning_details:array"
    )


def test_ambiguous_reasoning_aliases_fail_closed():
    message = {"role": "assistant", "reasoning": "first", "reasoning_text": "second"}
    raw = json.dumps({"model": MODEL, "messages": [message]}).encode()
    with pytest.raises(relay.RelayError, match="rule=assistant_text_reasoning"):
        relay.validate_request("POST", relay.CHAT_PATH, raw, MODEL)


@pytest.mark.parametrize(("method", "path", "body"), [
    ("GET", "/v1/chat/completions", BODY),
    ("POST", "/api/pull", BODY),
    ("POST", "/v1/chat/completions?forward=1", BODY),
    ("POST", "/v1/chat/completions", BODY.replace(b"qwen3.5:9b", b"hosted")),
    ("POST", "/v1/chat/completions", BODY.replace(b'"stream":true', b'"base_url":"https://example.invalid"')),
    ("POST", "/v1/chat/completions", BODY.replace(b'"stream":true', b'"stream":true,"stream":false')),
    ("POST", "/v1/chat/completions", BODY.replace(b'"stream":true', b'"max_tokens":4097')),
])
def test_relay_denies_unapproved_http_and_model(method, path, body):
    with pytest.raises(relay.RelayError):
        relay.validate_request(method, path, body, MODEL)


def test_relay_streams_only_to_literal_approved_host(monkeypatch):
    class Response:
        status = 200
        length = None
        headers = type("Headers", (), {"get_content_type": lambda self: "text/event-stream"})()

        def __enter__(self):
            self.blocks = iter((b"data: ", b"[DONE]\n\n", b""))
            return self

        def __exit__(self, *_):
            pass

        def read1(self, size):
            assert size > 0
            return next(self.blocks)

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 11434)
            self.sock = self

        def connect(self):
            pass

        def settimeout(self, value):
            assert value > 0

        def request(self, method, path, *, body, headers):
            assert (method, path) == ("POST", relay.CHAT_PATH)
            assert json.loads(body)["max_tokens"] == 4096
            assert headers == {"Content-Type": "application/json"}

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(relay.http.client, "HTTPConnection", Connection)
    content_types, chunks = [], []
    cancel = Event()
    size = relay.relay_chat(
        "http://127.0.0.1:11434", MODEL, "POST", relay.CHAT_PATH, BODY,
        timeout=1, cancel=cancel, start=content_types.append, write=chunks.append,
    )
    assert content_types == ["text/event-stream"]
    assert size == len(b"data: [DONE]\n\n") and len(chunks) == 2
    with pytest.raises(relay.RelayError, match="cancelled"):
        cancel.set()
        relay.relay_chat(
            "http://127.0.0.1:11434", MODEL, "POST", relay.CHAT_PATH, BODY,
            timeout=1, cancel=cancel, start=content_types.append, write=chunks.append,
        )
