import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from threading import Event, Thread

import pytest

pytest.importorskip("pydantic")
transport = import_module("agentforge.local_transport")
diagnostics = import_module("agentforge.native_diagnostics")
fixture = import_module("test_native_worker")

CHILD = """
import sys
from pathlib import Path
from agentforge.native_worker import run
sys.exit(run(sys.argv[1], 16384, sys.argv[2], Path(sys.argv[3]), (), ('result.py',)))
"""


@pytest.mark.parametrize("mode", ["invalid", "claim", "incomplete", "timeout", "cancel"])
def test_native_real_attachment_keeps_settlement_and_failure_distinct(tmp_path, mode):
    cancel, release, received = Event(), Event(), Event()

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if body["model"] != fixture.MODEL or body["stream"] is not False:
                self.send_error(400)
                return
            received.set()
            if mode in ("timeout", "cancel"):
                if mode == "cancel":
                    cancel.set()
                release.wait(timeout=8)
                return
            answer = fixture.answer(1) if mode == "claim" else b"{" if mode == "incomplete" else b"invalid"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(answer) + int(mode == "incomplete")))
            self.end_headers()
            self.wfile.write(answer)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as upstream:
        server = Thread(target=upstream.serve_forever, daemon=True)
        server.start()
        try:
            observation = transport.supervise(
                (sys.executable, "-I", "-c", CHILD, fixture.MODEL, fixture.PROMPT, str(tmp_path)),
                tmp_path, f"http://127.0.0.1:{upstream.server_port}", fixture.MODEL,
                timeout=3 if mode == "timeout" else 8, limit=16_384, cancel=cancel, compact_events=True,
            )
        finally:
            release.set()
            upstream.shutdown()
            server.join(timeout=5)
    assert received.is_set() and observation.inference["forwarded"] == 1
    assert not (tmp_path / "result.py").exists()
    if mode in ("invalid", "claim"):
        reason = "invalid_response" if mode == "invalid" else "missing_finish"
        assert (observation.status, observation.process_state, observation.upstream_state) == (
            "EXITED", "COMPLETED", "SETTLED",
        )
        assert observation.exit_code == (21 if mode == "invalid" else 20)
        assert diagnostics.native_summary(diagnostics.native_events(observation.stderr))["terminal"] == reason
    else:
        assert observation.process_state == observation.upstream_state == "UNCERTAIN"
        assert observation.inference["completed"] == 0
        assert observation.status in {"incomplete": ("ERROR",), "timeout": ("TIMEOUT", "ERROR"),
                                      "cancel": ("INTERRUPTED", "ERROR")}[mode]


def test_untrusted_or_out_of_order_native_summary_is_rejected():
    assert not diagnostics.native_events(b'AF058_NATIVE {"terminal":"private payload"}\n')
    assert diagnostics.native_summary([{"turn": 2, "tool": "finish"}, {"terminal": "finished"}]) is None
    assert diagnostics.native_summary([{"turn": 1, "tool": "finish", "prompt_tokens": True}]) is None
