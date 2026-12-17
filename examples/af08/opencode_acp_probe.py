"""Metadata-only ACP capability probe of a reviewed OpenCode image."""

import argparse
import json
import shutil
from pathlib import Path
from threading import Event
from uuid import uuid4

from agentforge.docker_backend import DockerBackend
from agentforge.gate_engine import redact

PROBE = r"""
import json, os, queue, runpy, subprocess, threading
from pathlib import Path
root = Path("/tmp/af08-acp")
root.mkdir()
project = root / "synthetic"
project.mkdir()
config_dir = root / "config" / "opencode"
config_dir.mkdir(parents=True)
settings = runpy.run_path("/opt/agentforge/run_opencode.py")["config"]("fixture-model", 12345, 8192)
(config_dir / "opencode.json").write_text(json.dumps(settings))
env = {"HOME": str(root), "XDG_CONFIG_HOME": str(config_dir.parent), "XDG_DATA_HOME": str(root / "data"),
       "XDG_STATE_HOME": str(root / "state"), "XDG_CACHE_HOME": str(root / "cache"), "PATH": "/usr/bin:/bin",
       "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_TELEMETRY": "1"}
proc = subprocess.Popen(["/usr/local/bin/opencode", "acp"], cwd=project, env=env,
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
messages = queue.Queue(maxsize=32)
def drain():
    while True:
        line = proc.stdout.readline(8193)
        if not line or len(line) > 8192:
            messages.put(None, timeout=1)
            return
        messages.put(json.loads(line), timeout=1)
reader = threading.Thread(target=drain, daemon=True)
reader.start()
def request(number, method, params):
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}).encode() + b"\n")
    proc.stdin.flush()
    for _ in range(32):
        response = messages.get(timeout=5)
        if response is None:
            raise RuntimeError("ACP stream ended or exceeded its bound")
        if response.get("id") == number:
            if "error" in response:
                raise RuntimeError("ACP request rejected: " + method + " code " + str(response["error"].get("code")))
            return response["result"]
    raise RuntimeError("ACP response not found in bounded notification stream")
try:
    init = request(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    print(json.dumps({"protocol": init.get("protocolVersion"), "agent": init.get("agentInfo", {}).get("name")}))
    session = request(2, "session/new", {"cwd": str(project), "mcpServers": []})
    options = session.get("configOptions", [])
    models = [item for item in options if item.get("category") == "model"]
    approved = "af-local/fixture-model"
    selected = None
    if len(models) == 1:
        option = models[0]
        # Restrict the probe to the literal configured synthetic model.
        if any(isinstance(item, dict) and item.get("value") == approved for item in option.get("options", [])):
            reply = request(3, "session/set_config_option",
                            {"sessionId": session["sessionId"], "configId": option["id"], "value": approved})
            selected = next((item.get("currentValue") for item in reply["configOptions"]
                             if item.get("id") == option["id"]), None)
    print(json.dumps({"session_created": bool(session.get("sessionId")), "model_option": bool(models),
                      "approved_model_selected": selected == approved, "prompt_sent": False}))
finally:
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=3)
    reader.join(timeout=1)
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--state", required=True, type=Path)
    args = parser.parse_args()
    root = args.state.resolve() / f"acp-{uuid4().hex}"
    root.mkdir(parents=True)
    backend = DockerBackend(Path(shutil.which("docker")).resolve(strict=True), root)
    result = backend.run_offline(args.image, ("/usr/local/bin/python", "-IB", "-c", PROBE), 30, 4096, Event())
    print(json.dumps({"status": result.status, "exit": result.exit_code, "process": result.process_state}))
    for line in result.stdout.splitlines():
        print(json.dumps(json.loads(line)))
    if result.exit_code:
        print(redact(result.stderr.decode("utf-8", errors="replace"))[:1500])
    return 0 if result.status == "EXITED" and result.exit_code == 0 and result.process_state == "COMPLETED" else 3


if __name__ == "__main__":
    raise SystemExit(main())
