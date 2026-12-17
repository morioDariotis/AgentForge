import json
import os
import shutil
from importlib import import_module
from io import BytesIO
from pathlib import Path
from threading import Event
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import pytest

pytest.importorskip("pydantic")
inference = import_module("agentforge.inference")
transport = import_module("agentforge.local_transport")
bridge = import_module("agentforge.container_bridge")
relay = import_module("agentforge.ollama_relay")


def build_policy(*, requests=4, micros=20_000, mode="HYBRID"):
    return inference.InferencePolicy.model_validate_json(json.dumps({
        "mode": mode, "endpoint": "https://provider.invalid/api/v1",
        "budget": {"micros": micros, "tokens": 65_536, "requests": requests, "seconds": 300},
        "paid": [{"role": role, "model": model, "input_ceiling": 8192, "output_ceiling": 180,
                  "input_micros_per_million": 1_000_000, "output_micros_per_million": 2_000_000}
                 for role, model in (("architect", "fixture-plan"), ("escalation", "fixture-code"))],
    }))


def test_cloud_framing_keeps_credential_and_provider_endpoint_out_of_workspace():
    policy = build_policy()
    observed = []
    def upstream(host, port, path, body, *, authorization, start, write, **_):
        observed.append((host, port, path, authorization, json.loads(body)))
        start("text/event-stream")
        for item in ({"model": "fixture-code", "choices": [{"delta": {"content": "fixture"}}]},
                     {"model": "fixture-code", "choices": [], "usage": {
                         "prompt_tokens": 15, "completion_tokens": 3, "total_tokens": 18,
                     }}):
            write(b"data: " + json.dumps(item).encode() + b"\n\n")
        write(b"data: [DONE]\n\n")

    session = inference.InferenceSession(policy, "not-a-real-credential", send_cloud=upstream)
    identity = policy.route_identity("escalation")
    incoming, outgoing = BytesIO(), BytesIO()
    bridge.send(incoming, b"Q", 1, json.dumps({
        "model": identity.model, "messages": [{"role": "user", "content": "allowed file"}],
        "stream": True, "max_tokens": 1000,
    }).encode())
    incoming.seek(0)
    finished, _ = transport.dispatch(
        incoming, outgoing, identity.endpoint, identity.model, deadline=monotonic() + 10, cancel=Event(),
        inference=lambda *args, **kwargs: session.exchange(identity, "escalation", *args, **kwargs),
    )
    assert finished == 1
    _, _, _, key, outbound = observed[0]
    assert observed[0][:3] == ("provider.invalid", 443, "/api/v1/chat/completions")
    assert key == "not-a-real-credential"
    assert outbound["model"] == "fixture-code" and outbound["max_completion_tokens"] == 180
    assert outbound["stream_options"] == {"include_usage": True}
    encoded = outgoing.getvalue()
    assert b"af-cloud-escalation" in encoded
    assert all(value not in encoded for value in (b"not-a-real-credential", b"fixture-code", b"provider.invalid"))
    row, = session.ledger.summary()["requests"]
    assert (row["input_tokens"], row["output_tokens"], row["estimated_micros"], row["state"]) == (15, 3, 21, "reported")


def test_paid_response_header_failure_preserves_upstream_completion():
    policy = build_policy()
    identity = policy.route_identity("escalation")
    events = []

    def upstream(*_, start, write, observe, **kwargs):
        observe("authorized", 1)
        observe("forwarded", 1)
        start("application/json")
        write(json.dumps({"model": "fixture-code", "choices": [],
                          "usage": {"prompt_tokens": 15, "completion_tokens": 3}}).encode())

    session = inference.InferenceSession(policy, "fixture", send_cloud=upstream)
    incoming = BytesIO()
    bridge.send(incoming, b"Q", 1, json.dumps({"model": identity.model,
                "messages": [{"role": "user", "content": "fixture"}]}).encode())
    incoming.seek(0)

    class ClosedWriter(BytesIO):
        def write(self, data):
            raise OSError(22, "Invalid argument")

    with pytest.raises(OSError):
        transport.dispatch(incoming, ClosedWriter(), identity.endpoint, identity.model,
                           deadline=monotonic() + 10, cancel=Event(),
                           observe=lambda key, count: events.append((key, count)),
                           inference=lambda *args, **kwargs: session.exchange(identity, "escalation", *args, **kwargs))
    assert ("upstream_finished", 1) in events and ("completed", 1) not in events
    assert session.ledger.summary()["requests"][0]["state"] == "reported"


def test_budget_reserves_atomically_and_keeps_interrupted_cost_unknown():
    reservations = []
    policy = build_policy(micros=8552)
    def upstream(*_, **options):
        reservations.append(session.ledger.summary()["requests"][-1])
        options["cancel"].set()
        raise relay.RelayError("Inference cancelled or timed out")
    session = inference.InferenceSession(policy, "fake-key", send_cloud=upstream)
    identity = policy.route_identity("architect")
    body = json.dumps({"model": identity.model, "messages": [{"role": "user", "content": "plan"}]}).encode()

    def exchange(cancel):
        session.exchange(identity, "architect", identity.endpoint, identity.model, "POST", relay.CHAT_PATH, body,
                         timeout=5, cancel=cancel, start=lambda _: None, write=lambda _: None)

    with pytest.raises(relay.RelayError, match="cancelled"):
        exchange(Event())
    assert reservations[0]["state"] == "reserved" and reservations[0]["charged_micros"] == 8552
    with pytest.raises(relay.RelayError, match="cannot cover"):
        exchange(Event())
    row, = session.ledger.summary()["requests"]
    assert row["state"] == "usage_unknown" and row["estimated_micros"] is None
    assert len(reservations) == 1 and session.ledger.summary()["denied"]


@pytest.mark.parametrize("endpoint", ["http://cloud.invalid/v1", "https://user@cloud.invalid",
                                      "https://cloud.invalid/v1?redirect=x", "https://cloud.invalid/a/../v1"])
def test_provider_destination_rejects_ambiguous_or_insecure_urls(endpoint):
    with pytest.raises(ValueError):
        inference.endpoint_parts(endpoint)


def test_gateway_bound_violation_disables_later_requests():
    policy = build_policy()
    ledger = inference.BudgetLedger(policy.budget)
    model = policy.model("architect")
    row = ledger.reserve("architect", model, 8192, 180)
    with pytest.raises(relay.RelayError, match="exceeded"):
        ledger.settle(row, model, (50, 181))
    with pytest.raises(relay.RelayError, match="cannot cover"):
        ledger.reserve("architect", model, 8192, 180)
    assert ledger.summary()["requests"][0]["output_tokens"] == 181


def test_https_request_has_exact_path_and_never_follows_redirect(monkeypatch):
    observed = []
    class Redirect:
        status = 307

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    class TLSConnection:
        def __init__(self, host, port, *, timeout):
            assert 0 < timeout <= 5
            observed.append((host, port))
            self.sock = SimpleNamespace(settimeout=lambda _: None)

        def connect(self):
            pass

        def request(self, method, path, *, body, headers):
            observed.append((method, path, body, headers))

        def getresponse(self):
            return Redirect()

        def close(self):
            pass

    monkeypatch.setattr(relay.http.client, "HTTPSConnection", TLSConnection)
    with pytest.raises(relay.RelayError, match="HTTP 307"):
        relay.exchange_chat("provider.invalid", 443, "/v1/chat/completions", b"fixture", authorization="host-credential",
                            timeout=5, cancel=Event(), start=lambda _: pytest.fail("redirect produced a completion"),
                            write=lambda _: pytest.fail("redirected response body was forwarded"))
    assert observed == [("provider.invalid", 443), ("POST", "/v1/chat/completions", b"fixture",
                                                    {"Content-Type": "application/json",
                                                     "Authorization": "Bearer host-credential"})]


@pytest.mark.skipif(os.environ.get("AF071_CLOUD_DOCKER") != "1", reason="requires the approved OpenCode image")
@pytest.mark.parametrize("deepseek", [False, True])
def test_real_opencode_uses_metered_cloud_alias_without_network_or_credentials(tmp_path, deepseek):
    docker = import_module("agentforge.docker_backend")
    bundle = import_module("agentforge.workspace_bundle")
    adapter = import_module("agentforge.docker_adapter")
    sample = import_module("test_opencode_multiturn")
    image = "sha256:f72ab21bdff3dec1976ff16d435f4da502b249a809567a7ea3905ce87c860c25"
    engine = docker.DockerBackend(Path(shutil.which("docker")).resolve(strict=True), tmp_path)
    assert engine.toolchain(image)[0] == "2.4.3"
    base = build_policy()
    policy = base.model_copy(update={"paid": tuple(item.model_copy(update={"input_ceiling": 32768})
                                                  for item in base.paid),
                                     "budget": inference.SpendLimit(micros=300_000, tokens=300_000,
                                                                    requests=8, seconds=180)})
    if deepseek:
        fixture = import_module("agentforge.deepseek_probe").policy(300000, 1200000)
        policy = fixture.model_copy(update={"budget": policy.budget.model_copy(
            update={"micros": 3500000, "tokens": 9000000})})
    role = "implementation" if deepseek else "escalation"
    identity = policy.route_identity(role)
    requests = []
    credential = "placeholder-host-only-credential"

    def upstream(host, port, path, body, *, authorization, start, write, **transport):
        expected = ("api.deepseek.com", 443, "/chat/completions") if deepseek else (
            "provider.invalid", 443, "/api/v1/chat/completions")
        assert (host, port, path) == expected and authorization == credential
        assert credential.encode() not in body
        payload = json.loads(body)
        assert payload["model"] == ("deepseek-flash" if deepseek else "fixture-code")
        if deepseek:
            assert payload["thinking"] == {"type": "disabled"} and "max_tokens" in payload
        tools = tuple(item["function"]["name"] for item in payload.get("tools", ()))
        tool_results = sum(message["role"] == "tool" for message in payload["messages"])
        requests.append((tools, tool_results))
        if tools and not tool_results:
            assert "write" in tools and "bash" not in tools
            data = sample.completion(len(requests), "write", {"path": "/workspace/work/out.txt", "content": "verified\n"})
        else:
            data = sample.completion(len(requests))
        observe = transport.get("observe")
        if observe:
            for name in ("authorized", "forwarded"):
                observe(name, 1)
            observe("http_status", 200)
        start("text/event-stream")
        if deepseek:
            chunks = [json.loads(line[5:]) for line in data.splitlines()
                      if line.startswith(b"data:") and line[5:].strip() != b"[DONE]"]
            usage = chunks.pop()["usage"]
            chunks[-1]["usage"] = usage
            for chunk in chunks:
                chunk["model"] = "deepseek-flash"
                write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
            write(b"data: [DONE]\n\n")
        else:
            write(data.replace(sample.MODEL.encode(), b"fixture-code"))

    engine.inference = inference.InferenceSession(policy, credential, send_cloud=upstream)
    seed = adapter.DockerAdapter._seed(
        {"work/input.txt": b"original\n"}, b'{"mode":"escalation","task":"Write work/out.txt"}', ("work/out.txt",),
    )
    run_id = uuid4().hex

    def persist(observation, archive):
        assert observation.process_state == "COMPLETED"
        assert bundle.decode(archive) == {"work/input.txt": b"original\n", "work/out.txt": b"verified\n"}
        assert credential.encode() not in archive
        return {"scoped": True}

    result = engine.run_workspace(run_id, image, ("/usr/local/bin/python", "/opt/agentforge/generic_workspace.py",
                                                  identity.model, "8192"),
                                  identity=identity, timeout=100, limit=16384, cancel=Event(),
                                  persist=persist, seed=seed)
    assert result["evidence"] == {"scoped": True}
    assert result["resources_removed"] is True
    assert any(tools and results for tools, results in requests)
    ledger = engine.inference.ledger.summary()
    assert len(ledger["requests"]) == len(requests)
    assert all(row["state"] == "reported" and row["role"] == role for row in ledger["requests"])
    assert credential not in json.dumps(ledger)
