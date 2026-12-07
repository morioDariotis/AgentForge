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
