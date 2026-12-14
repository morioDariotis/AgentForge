import errno
import http.client
import io
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib import import_module
from threading import Event, Thread

import pytest

pytest.importorskip("pydantic")
bridge = import_module("agentforge.container_bridge")
transport = import_module("agentforge.local_transport")

FRONTEND = r"""
import struct
import sys

stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
assert stdin.readline() == b'fixture-seed\n'
request = b'{"model":"fixture","messages":[{"role":"user","content":"synthetic"}],"stream":true}'
header = struct.Struct('!cII')
stdout.write(header.pack(b'Q', 1, len(request)) + request)
stdout.flush()
payload = bytearray()
while True:
    kind, identifier, length = header.unpack(stdin.read(header.size))
    assert identifier == 1
    body = stdin.read(length)
    if kind == b'D':
        payload.extend(body)
    if kind == b'Z':
        break
assert payload == b'data: [DONE]\n\n'
"""


@pytest.fixture
def synthetic_upstream():
    requests = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            assert self.path == bridge.CHAT_PATH
            self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(1)
            response = b"data: [DONE]\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(response) + int(self.server.truncate)))
            self.end_headers()
            self.wfile.write(response)

    with HTTPServer(("127.0.0.1", 0), Upstream) as server:
        server.truncate = False
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        yield server, requests
        server.shutdown()
        worker.join(timeout=5)


def attach(tmp_path, server, *, code=FRONTEND, progress=None, timeout=5):
    return transport.supervise(
        (sys.executable, "-I", "-c", code), tmp_path, f"http://127.0.0.1:{server.server_port}", "fixture",
        timeout=timeout, limit=1024, cancel=Event(), seed=b"fixture-seed", progress=progress,
        require_inference=True,
    )


def inject_pipe_errors(monkeypatch, faults, *, report_open=()):
    original = subprocess.Popen
    operations = []

    class FaultPipe:
        def __init__(self, stream, name):
            self.stream = stream
            self.name = name

        def __getattr__(self, operation):
            if operation == "closed" and self.name in report_open:
                return False
            actual = getattr(self.stream, operation)
            error = faults.get((self.name, operation))
            if error is None:
                return actual

            def invoke(*args):
                operations.append((self.name, operation))
                if operation == "close":
                    actual(*args)
                exc = OSError(error, "synthetic private input must never enter diagnostics")
                exc.winerror = 6
                raise exc

            return invoke

    def launch(*args, **kwargs):
        child = original(*args, **kwargs)
        for name in ("stdin", "stdout", "stderr"):
            setattr(child, name, FaultPipe(getattr(child, name), name))
        return child

    monkeypatch.setattr(transport.subprocess, "Popen", launch)
    return operations


@pytest.mark.parametrize("name", ["stdin", "stdout", "stderr"])
def test_real_pipe_close_error_preserves_settled_exchange(tmp_path, monkeypatch, synthetic_upstream, name):
    operations = inject_pipe_errors(monkeypatch, {(name, "close"): errno.EINVAL})
    server, _ = synthetic_upstream
    result = attach(tmp_path, server)
    assert operations == [(name, "close")]
    assert result.status == "ERROR" and result.exit_code == 0 and result.process_state == "COMPLETED"
    assert result.retryable_close and result.upstream_state == "SETTLED" and result.upstream_finished == 1
    assert result.inference == {"received": 1, "authorized": 1, "forwarded": 1, "completed": 1, "http_status": [200]}
    assert result.pipe_cleanup == {
        pipe: "closed_with_error" if pipe == name else "closed" for pipe in transport.PIPE_NAMES
    }
    issue, = result.failures
    assert (issue["operation"], issue["errno"], issue["winerror"]) == (f"{name}.close", 22, 6)
    assert issue["traceback"] and "private input" not in repr(result.failures)


def test_unconfirmed_pipe_closure_is_not_retryable(tmp_path, monkeypatch, synthetic_upstream):
    inject_pipe_errors(monkeypatch, {("stdin", "close"): errno.EINVAL}, report_open=("stdin",))
    server, _ = synthetic_upstream
    result = attach(tmp_path, server)
    assert result.process_state == "COMPLETED" and result.exit_code == 0
    assert result.pipe_cleanup["stdin"] == "error" and not result.retryable_close


def test_primary_and_all_cleanup_failures_are_distinct(tmp_path, monkeypatch, synthetic_upstream):
    operations = inject_pipe_errors(monkeypatch, {
        ("stdin", "flush"): errno.EPIPE,
        **{(pipe, "close"): errno.EINVAL for pipe in transport.PIPE_NAMES},
    })
    server, requests = synthetic_upstream
    result = attach(tmp_path, server)
    assert result.status == "ERROR" and result.process_state == "COMPLETED"
    assert not result.retryable_close and not requests
    assert [issue["operation"] for issue in result.failures] == [
        "stdin.seed_flush", "stdin.close", "stdout.close", "stderr.close",
    ]
    assert result.failures[0]["exception"] == "BrokenPipeError" and result.failures[0]["errno"] == errno.EPIPE
    assert len(operations) == 4


def test_incomplete_forwarded_request_remains_uncertain_after_child_exit(tmp_path, monkeypatch, synthetic_upstream):
    inject_pipe_errors(monkeypatch, {("stderr", "close"): errno.EINVAL})
    server, _ = synthetic_upstream
    server.truncate = True
    result = attach(tmp_path, server)
    assert result.exit_code is not None and result.process_state == "UNCERTAIN"
    assert result.upstream_state == "UNCERTAIN" and result.upstream_finished == 0
    assert (result.inference["forwarded"], result.inference["completed"]) == (1, 0)
    assert not result.retryable_close
    assert [issue["operation"] for issue in result.failures] == ["upstream.exchange", "stderr.close"]


def test_refused_host_connect_records_stage_before_any_forwarding(tmp_path, monkeypatch, synthetic_upstream):
    server, requests = synthetic_upstream

    def refuse(_):
        raise ConnectionRefusedError(errno.ECONNREFUSED, "synthetic private endpoint")

    monkeypatch.setattr(http.client.HTTPConnection, "connect", refuse)
    result = attach(tmp_path, server)
    issue, = result.failures
    assert issue["operation"] == "upstream.connect" and issue["errno"] == errno.ECONNREFUSED
    assert result.process_state == "COMPLETED" and result.upstream_state == "SETTLED" and not requests
    assert (result.inference["received"], result.inference["authorized"], result.inference["forwarded"]) == (1, 1, 0)
    assert "private endpoint" not in repr(result.failures)


def test_progress_failure_preserves_counters_and_prohibits_retry(tmp_path, synthetic_upstream):
    server, _ = synthetic_upstream

    def progress(_received, _completed):
        raise RuntimeError("synthetic callback arguments are private")

    result = attach(tmp_path, server, progress=progress)
    assert result.status == "ERROR" and not result.retryable_close and result.inference["received"] == 1
    assert any(issue["operation"] == "progress.callback" for issue in result.failures)
    assert "private" not in repr(result.failures)


def test_child_start_and_worker_start_failures_return_structured_evidence(tmp_path, monkeypatch, synthetic_upstream):
    server, _ = synthetic_upstream

    def fail(*_args, **_kwargs):
        raise OSError(errno.EINVAL, "synthetic")

    with monkeypatch.context() as patch:
        patch.setattr(transport.subprocess, "Popen", fail)
        not_started = attach(tmp_path, server)
    assert not_started.process_state == "NOT_STARTED" and not_started.failures[0]["operation"] == "frontend.start"
    monkeypatch.setattr(transport, "Thread", fail)
    settled = attach(tmp_path, server)
    assert settled.process_state == "COMPLETED" and settled.failures[0]["operation"] == "worker.exchange.start"
    assert settled.pipe_cleanup == dict.fromkeys(transport.PIPE_NAMES, "closed")


def test_30_sequential_real_subprocess_attachments(tmp_path, synthetic_upstream):
    server, requests = synthetic_upstream
    for _ in range(30):
        result = attach(tmp_path, server)
        assert result.status == "EXITED" and result.exit_code == 0
        assert (result.process_state, result.upstream_state, result.upstream_finished) == ("COMPLETED", "SETTLED", 1)
        assert result.inference["completed"] == 1 and not result.failures
        assert result.pipe_cleanup == dict.fromkeys(transport.PIPE_NAMES, "closed")
    assert len(requests) == 30


def test_compact_capture_preserves_terminal_evidence_through_v3_style_tool_output(tmp_path):
    code = r"""
import base64, json, sys
def event(value):
    sys.stderr.write('AF03_EVENT ' + base64.b64encode(json.dumps(value).encode()).decode() + '\n')
for _ in range(7):
    event({'type':'tool_use','part':{'state':{'status':'error','input':'private'*700}}})
event({'type':'step_finish','part':{'tokens':{'input':28,'output':17}}})
sys.stderr.write('AF03_PROVIDER_EXIT 0\n')
"""
    options = {"timeout": 5, "limit": 16_384, "cancel": Event()}
    args = (sys.executable, "-I", "-c", code), tmp_path, "http://127.0.0.1:1", "fixture"
    assert transport.supervise(*args, **options).status == "LIMIT"
    result = transport.supervise(*args, **options, compact_events=True)
    assert result.status == "EXITED" and result.exit_code == 0
    assert result.diagnostic_wire_bytes > 16_384 > len(result.stderr)
    assert result.stderr.count(b"AF03_EVENT ") == 8 and b"AF03_PROVIDER_EXIT 0" in result.stderr


def test_compact_capture_keeps_a_hard_wire_limit(tmp_path):
    code = "import sys; sys.stderr.buffer.write(b'x' * 300000)"
    result = transport.supervise((sys.executable, "-I", "-c", code), tmp_path,
                                 "http://127.0.0.1:1", "fixture", timeout=5, limit=16_384,
                                 cancel=Event(), compact_events=True)
    assert result.status == "LIMIT" and result.diagnostic_wire_bytes > transport.DIAGNOSTIC_WIRE_BYTES


def test_supervisor_interrupts_blocked_protocol_read(tmp_path):
    result = transport.supervise(
        (sys.executable, "-c", "import time; time.sleep(60)"), tmp_path, "http://127.0.0.1:11434", "fixture",
        timeout=0.25, limit=1024, cancel=Event(),
    )
    assert result.status == "TIMEOUT"
    assert result.process_state == "COMPLETED"
    assert result.duration_seconds >= 0.25 and "deadline" in result.detail


def test_supervisor_rejects_malformed_frontend(tmp_path):
    result = transport.supervise(
        (sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'X'*9)"),
        tmp_path, "http://127.0.0.1:11434", "fixture", timeout=5, limit=1024, cancel=Event(),
    )
    assert result.status == "ERROR"
    assert result.process_state == "COMPLETED"
    assert result.detail.startswith("Invalid inference frame header")


@pytest.mark.parametrize(("code", "detail"), [
    ("pass", "No inference requests received"),
    ("import sys; sys.stderr.write('provider startup failed'); sys.exit(7)", "frontend exit 7"),
])
def test_supervisor_reports_no_inference_and_nonzero_startup(tmp_path, code, detail):
    result = transport.supervise(
        (sys.executable, "-c", code), tmp_path, "http://127.0.0.1:11434", "fixture",
        timeout=5, limit=1024, cancel=Event(), require_inference=True,
    )
    assert detail in result.detail
    assert result.inference == {"received": 0, "authorized": 0, "forwarded": 0, "completed": 0, "http_status": []}
    if "sys.exit" in code:
        assert result.exit_code == 7 and b"provider startup failed" in result.stderr


def test_policy_rejection_preserves_reason_and_counters():
    raw = io.BytesIO()
    bridge.send(raw, b"Q", 1, b'{"model":"unapproved"}')
    raw.seek(0)
    counters = []
    with pytest.raises(bridge.ProtocolError, match="unauthorized parameter or model"):
        transport.dispatch(raw, io.BytesIO(), "http://127.0.0.1:11434", "fixture",
                           deadline=time.monotonic() + 5, cancel=Event(),
                           observe=lambda key, value: counters.append((key, value)))
    assert counters == [("received", 1)]


def test_framing_rejects_truncation_and_oversize():
    for frame in (b"Q", bridge.HEADER.pack(b"Q", 1, 4) + b"x",
                  bridge.HEADER.pack(b"Q", 1, bridge.FRAME_LIMITS[b"Q"] + 1)):
        with pytest.raises(bridge.ProtocolError):
            bridge.receive(io.BytesIO(frame))


@pytest.mark.parametrize("truncate", [False, True])
def test_actual_subprocess_bridge_streams_real_loopback_response(truncate):
    request = b'{"model":"fixture","messages":[{"role":"user","content":"test"}],"stream":true}'
    response = b"data: [DONE]\n\n"
    arrived = Event()

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == bridge.CHAT_PATH
            body = self.rfile.read(int(self.headers["Content-Length"]))
            assert b'"max_tokens":4096' in body
            arrived.set()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(response) + int(truncate)))
            self.end_headers()
            self.wfile.write(response)

    with HTTPServer(("127.0.0.1", 0), Upstream) as upstream:
        server = Thread(target=upstream.serve_forever, daemon=True)
        server.start()
        try:
            with subprocess.Popen(
                [sys.executable, bridge.__file__, "0"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as process, ThreadPoolExecutor() as workers:
                try:
                    port = int(workers.submit(process.stderr.readline).result(timeout=5))
                    dispatch = workers.submit(
                        transport.dispatch, process.stdout, process.stdin,
                        f"http://127.0.0.1:{upstream.server_port}", "fixture",
                        deadline=time.monotonic() + 10, cancel=Event(),
                    )
                    client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        client.request("POST", "/api/pull", request)
                        with client.getresponse() as result:
                            assert result.status == 403
                        assert not arrived.is_set()
                        client.request("POST", bridge.CHAT_PATH, request)
                        with client.getresponse() as result:
                            assert result.status == 200
                            if truncate:
                                with pytest.raises(http.client.IncompleteRead):
                                    result.read()
                            else:
                                assert result.read() == response
                        assert arrived.is_set()
                    finally:
                        client.close()
                finally:
                    process.terminate()
                    process.wait(timeout=5)
                if truncate:
                    with pytest.raises(bridge.ProtocolError, match="not completed"):
                        dispatch.result(timeout=5)
                else:
                    assert dispatch.result(timeout=5)[0] == 1
        finally:
            upstream.shutdown()
            server.join(timeout=5)
