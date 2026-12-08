"""Inspect tools actually sent by desktop OpenCode to an inert synthetic upstream."""

import argparse
import base64
import json
import re
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Thread

from .docker_backend import DockerBackend
from .local_model_identity import LocalIdentity
from .ollama_relay import CHAT_PATH, MAX_REQUEST

MODEL = "qwen3.5:9b"
CLIENT = """
import base64, runpy, sys
from pathlib import Path
sys.path.insert(0, "/opt/agentforge")
runner = Path("/tmp/af03_probe_runner.py")
runner.write_bytes(base64.b64decode(sys.argv[2], validate=True))
namespace = runpy.run_path(str(runner))
run = namespace["run"]
run.__globals__["BRIDGE"] = Path("/opt/agentforge/container_bridge.py")
root = Path("/workspace/work")
root.mkdir()
for file in ("note.txt", "obsolete.txt"):
    (root / file).write_text("synthetic")
sys.exit(run(sys.argv[1], "Reply with OK. Do not call tools.", "8192",
    read_paths=("work/added.txt", "work/note.txt", "work/obsolete.txt"),
    write_paths=("work/added.txt", "work/note.txt", "work/obsolete.txt")))
"""


def catalog(payload: dict) -> tuple[str, ...]:
    tools = payload.get("tools")
    if payload.get("model") != MODEL or not isinstance(tools, list) or not 1 <= len(tools) <= 128:
        raise ValueError("Missing or unexpected model tool catalog")
    names = []
    for tool in tools:
        name = tool["function"]["name"]
        if tool["type"] != "function" or not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
            raise ValueError("Invalid catalog tool")
        names.append(name)
    if len(set(names)) != len(names):
        raise ValueError("Duplicate catalog tool")
    return tuple(sorted(names))


def response(stream: bool) -> tuple[str, bytes]:
    header = {"id": "af03-catalog", "created": 1, "model": MODEL}
    if stream:
        chunks = (
            {"delta": {"role": "assistant", "content": "OK"}, "finish_reason": None},
            {"delta": {}, "finish_reason": "stop"},
        )
        body = b"".join(
            b"data: " + json.dumps({**header, "object": "chat.completion.chunk",
                                    "choices": [{"index": 0, **chunk}]}).encode() + b"\n\n"
            for chunk in chunks
        )
        return "text/event-stream", body + b"data: [DONE]\n\n"
    body = {**header, "object": "chat.completion", "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"},
    ]}
    return "application/json", json.dumps(body).encode()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("docker", type=Path)
    parser.add_argument("state", type=Path)
    parser.add_argument("image")
    parser.add_argument("--runner", required=True, type=Path)
    args = parser.parse_args()
    args.state.mkdir(parents=True, exist_ok=True)
    backend = DockerBackend(args.docker, args.state)
    if backend.toolchain(args.image)[0] != "2.4.3":
        raise ValueError("Use the pinned OpenCode 2.4.3 image")
    runner = args.runner.read_bytes()
    if not 0 < len(runner) <= 8192:
        raise ValueError("Unexpected reviewed runner source size")
    catalogs = []

    class Fixture(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if self.path != CHAT_PATH or not 0 < length <= MAX_REQUEST:
                    raise ValueError("Invalid fixture request")
                payload = json.loads(self.rfile.read(length))
                if payload.get("model") != MODEL:
                    raise ValueError("Unexpected synthetic model")
                if payload.get("tools"):
                    catalogs.append(catalog(payload))
                content_type, body = response(payload.get("stream") is True)
            except (ValueError, KeyError, TypeError, AttributeError):
                self.send_error(400, "Invalid synthetic tool catalog request")
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Fixture) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            identity = LocalIdentity(endpoint=f"http://127.0.0.1:{server.server_port}", version="fixture",
                                     model=MODEL, digest="0" * 64, size=1, context_length=8192)
            result = backend._run(args.image, ("/usr/local/bin/python", "-c", CLIENT, MODEL,
                                                  base64.b64encode(runner).decode("ascii")),
                                  60, 65_536, Event(), relay=identity, synthetic_probe=True, probe_workspace=True)
        finally:
            server.shutdown()
            worker.join()
    observed = (bool(catalogs) and result.status == "EXITED" and result.exit_code == 0
                and result.process_state == "COMPLETED")
    print(json.dumps({"catalog_observed": observed, "catalogs": catalogs, "detail": result.detail,
                      "provider": "synthetic, no inference"}))
    return 0 if observed else 3


if __name__ == "__main__":
    raise SystemExit(main())
