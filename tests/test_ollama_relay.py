import json
from importlib import import_module
from threading import Event

import pytest

pytest.importorskip("pydantic")
relay = import_module("agentforge.ollama_relay")
MODEL = "qwen3.5:9b"
BODY = b'{"model":"qwen3.5:9b","messages":[{"role":"user","content":"fixture"}],"stream":true}'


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
