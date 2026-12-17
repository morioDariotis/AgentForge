"""Exercise the pinned OpenCode executable with synthetic HTTP responses only."""

import base64
import json
import os
import runpy
import shutil
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib import import_module
from io import BytesIO
from pathlib import Path
from threading import Event, Thread

import pytest

pytest.importorskip("pydantic")
backend = import_module("agentforge.docker_backend")
catalog = import_module("agentforge.opencode_tool_probe")
ROOT = Path(__file__).parents[1]
MODEL = "qwen3.5:9b"
IMAGE = "sha256:487991a7179f2430fb303c24ca963a6aa2ab58f789889a0d8d572f18f07c27fc"
OPENCODE = "a96b460eb050b92ae49ab6598d6652790870c8e211c325ad907f89ebd54ea184"
CLIENT = r"""
import base64, runpy, sys
from pathlib import Path
home = Path('/tmp/r02-probe')
home.mkdir()
sys.path.insert(0, str(home))
for name, data in zip(('run_opencode.py','container_bridge.py'), sys.argv[2:], strict=True):
    (home / name).write_bytes(base64.b64decode(data, validate=True))
ns = runpy.run_path(str(home / 'run_opencode.py'))
refuse = sys.argv[1] == 'refuse'
if refuse:
    fault = home / 'fault.py'
    fault.write_text('''import os, sys
from container_bridge import bridge_event, serve
def event(name, **fields):
    bridge_event(name, **fields)
    if name == "response_written" and fields.get("sequence") == 4:
        os._exit(23)
serve(int(sys.argv[1]), sys.stdin.buffer, sys.stdout.buffer, emit=event)
''')
    ns['run'].__globals__['BRIDGE'] = fault
root = Path('/workspace/work')
root.mkdir()
original = b'VALUE = 7\n' + (b'# ' + b'x' * 90 + b'\n') * (160 if sys.argv[1] == 'large' else 0)
(root / 'prerequisite.py').write_bytes(original)
status = ns['run']('qwen3.5:9b', 'Follow the synthetic fixture tool instructions.', '8192',
                   read_paths=('work/prerequisite.py','work/output.txt'), write_paths=('work/output.txt',))
if not refuse:
    assert (root / 'prerequisite.py').read_bytes() == original
    assert (root / 'output.txt').read_bytes() == b'7\n'
sys.exit(status)
"""


def completion(index, tool=None, arguments=None):
    header = {"id": f"fixture-{index}", "created": 1, "model": MODEL, "object": "chat.completion.chunk"}
    if tool is None:
        delta, reason = {"role": "assistant", "content": "Completed."}, "stop"
    else:
        delta = {"role": "assistant", "tool_calls": [
            {"index": 0, "id": f"call_{index}", "type": "function",
             "function": {"name": tool, "arguments": json.dumps(arguments)}},
        ]}
        reason = "tool_calls"
    chunks = [
        {**header, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
        {**header, "choices": [{"index": 0, "delta": {}, "finish_reason": reason}]},
        {**header, "choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 12, "total_tokens": 112}},
    ]
    return b"".join(b"data: " + json.dumps(chunk).encode() + b"\n\n" for chunk in chunks) + b"data: [DONE]\n\n"


def test_oversized_provider_event_is_drained_without_losing_next_event():
    runner = runpy.run_path(str(ROOT / "deploy/run_opencode.py"))
    oversized = b'{"type":"tool_use","part":"' + b"x" * 25_000 + b'"}\n'
    small = b'{"type":"step_finish","part":{}}\n'
    assert list(runner["provider_events"](BytesIO(oversized + small))) == [None, small]
    with pytest.raises(ValueError, match="scan limit"):
        list(runner["provider_events"](BytesIO(b"x" * (runner["EVENT_SCAN_BYTES"] + 1))))


@pytest.mark.skipif(os.environ.get("AF05_OPENCODE_PROBE") != "1", reason="requires the approved coding image")
@pytest.mark.parametrize("mode", ["complete", "refuse", "large"])
def test_pinned_opencode_uses_multi_turn_tools_and_records_listener_loss(tmp_path, mode):
    engine = backend.DockerBackend(Path(shutil.which("docker")).resolve(strict=True), tmp_path)
    image = os.environ.get("AF072_OPENCODE_IMAGE", IMAGE)
    assert engine.toolchain(image) == ("2.4.3", OPENCODE)
    inputs = (ROOT / "deploy/run_opencode.py", ROOT / "src/agentforge/container_bridge.py")
    helpers = tuple(base64.b64encode(path.read_bytes()).decode("ascii") for path in inputs)
    requests, failures = [], []
    prerequisite = "/workspace/work/prerequisite.py"
    output = "/workspace/work/output.txt"
    steps = (("read", {"path": prerequisite}), ("read", {"path": prerequisite}),
             ("write", {"path": output, "content": "7\n"}), ("read", {"path": output}))
    if mode == "large":
        steps = steps[1:]

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            try:
                assert self.path == "/v1/chat/completions"
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert payload["model"] == MODEL and payload.get("stream") is True
                tools = catalog.catalog(payload) if payload.get("tools") else ()
                messages = payload["messages"]
                count = sum(item["role"] == "tool" for item in messages)
                index = len(requests) + 1
                if tools:
                    assert "read" in tools and "write" in tools and count <= len(steps)
                    if count == 1:
                        assert any(item["role"] == "tool" and "VALUE = 7" in item["content"] for item in messages)
                    if count == len(steps):
                        assert any(item["role"] == "tool" and "output.txt" in item["content"] for item in messages)
                requests.append((bool(tools), count))
                body = completion(index, *steps[count]) if tools and count < len(steps) else completion(index)
            except (AssertionError, KeyError, TypeError, ValueError) as exc:
                failures.append(type(exc).__name__)
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Upstream) as upstream:
        server = Thread(target=upstream.serve_forever, daemon=True)
        server.start()
        try:
            identity = backend.LocalIdentity(endpoint=f"http://127.0.0.1:{upstream.server_port}", version="fixture",
                                             model=MODEL, digest="0" * 64, size=1, context_length=8192)
            result = engine._run(image, ("/usr/local/bin/python", "-c", CLIENT, mode, *helpers), 180, 65_536, Event(),
                                 relay=identity, synthetic_probe=True, probe_workspace=True)
        finally:
            upstream.shutdown()
            server.join(timeout=5)
    record, = tmp_path.glob("*/execution.json")
    observed = json.loads(record.read_bytes())
    print({"mode": mode, "requests": requests, "observation": observed})
    assert not failures and result.process_state == "COMPLETED" and observed["cleanup"] == "removed"
    assert result.inference["completed"] == len(requests) == result.upstream_finished
    primary = [count for tools, count in requests if tools]
    if mode in ("complete", "large"):
        assert result.status == "EXITED" and result.exit_code == 0
        if mode == "complete":
            assert primary == list(range(len(steps) + 1))
        else:
            # OpenCode can make auxiliary tool-capable calls that carry no tool history.
            # The required main exchange must still reach every ordered tool result.
            assert [value for value in primary if value] == list(range(1, len(steps) + 1))
            assert primary[0] == 0
        assert observed["provider_connection_fault"] is None and observed["provider_exit"] == 0
        assert {event["event"] for event in observed["bridge_events"]} >= {"bridge_shutdown", "response_written"}
        if mode == "large":
            assert "provider_event_omitted" in {event["event"] for event in observed["bridge_events"]}
    else:
        assert len(requests) == 4 and result.exit_code != 0 and observed["provider_exit"] != 0
        assert observed["provider_connection_fault"] == "local-bridge-unavailable"
    assert json.loads(record.with_name("lifecycle.json").read_bytes())["state"] == "REMOVED"
