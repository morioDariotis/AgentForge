"""Desktop-only Docker attachment probe using a fixed synthetic HTTP response."""

import argparse
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Thread

from .docker_backend import DockerBackend
from .local_model_identity import LocalIdentity

CLIENT = """
import json, sys
sys.path.insert(0, '/opt/agentforge')
from container_bridge import receive, send
body = b'{"model":"fixture","messages":[{"role":"user","content":"attachment probe"}]}'
send(sys.stdout.buffer, b'Q', 1, body)
assert receive(sys.stdin.buffer) == (b'H', 1, b'application/json')
chunks = []
while True:
    kind, sequence, payload = receive(sys.stdin.buffer)
    assert sequence == 1
    if kind == b'Z':
        break
    assert kind == b'D'
    chunks.append(payload)
assert json.loads(b''.join(chunks)) == {"fixture": True}
"""


class FixtureHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        if self.path != "/v1/chat/completions" or not 0 < size < 4096:
            self.send_error(400)
            return
        if json.loads(self.rfile.read(size)).get("model") != "fixture":
            self.send_error(403)
            return
        body = b'{"fixture":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("docker", type=Path)
    parser.add_argument("state", type=Path)
    parser.add_argument("image")
    args = parser.parse_args()
    args.state.mkdir(parents=True, exist_ok=True)
    backend = DockerBackend(args.docker, args.state)
    with HTTPServer(("127.0.0.1", 0), FixtureHandler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            identity = LocalIdentity(endpoint=f"http://127.0.0.1:{server.server_port}", version="fixture",
                                     model="fixture", digest="0" * 64, size=1, context_length=4096)
            result = backend._run(args.image, ("/usr/local/bin/python", "-c", CLIENT), 15, 4096, Event(),
                                  relay=identity, synthetic_probe=True)
        finally:
            server.shutdown()
            worker.join()
    observed = result.status == "EXITED" and result.exit_code == 0 and result.process_state == "COMPLETED"
    print(json.dumps({"attachment_probe": observed, "detail": result.detail,
                      "inference_counters": getattr(result, "inference", None)}))
    return 0 if observed else 3


if __name__ == "__main__":
    raise SystemExit(main())
