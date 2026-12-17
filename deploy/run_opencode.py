"""Run the pinned Linux provider and keep its events off the duplex protocol."""

import base64
import errno
import json
import socket
import subprocess
import sys
from pathlib import Path
from threading import Thread

BRIDGE = Path(__file__).with_name("container_bridge.py")
EVENT_PREFIX = b"AF05_BRIDGE "
EVENT_BYTES = 8192
EVENT_SCAN_BYTES = 2 * 1024 * 1024


def provider_events(stream):
    """Drain oversized diagnostic records in bounded chunks without killing OpenCode."""
    scanned = 0
    while line := stream.readline(EVENT_BYTES + 1):
        scanned += len(line)
        if scanned > EVENT_SCAN_BYTES:
            raise ValueError("Provider diagnostic scan limit")
        if len(line) > EVENT_BYTES:
            while not line.endswith(b"\n"):
                line = stream.readline(EVENT_BYTES + 1)
                scanned += len(line)
                if scanned > EVENT_SCAN_BYTES:
                    raise ValueError("Provider diagnostic scan limit")
                if not line:
                    break
            yield None
        else:
            yield line


def bridge_event(event: str, **fields: int) -> None:
    payload = json.dumps({"event": event, **fields}, separators=(",", ":")).encode("ascii")
    sys.stderr.buffer.write(EVENT_PREFIX + payload + b"\n")
    sys.stderr.buffer.flush()


def config(model: str, port: int, context: int, *, read_paths=("result.txt",), write_paths=("result.txt",)) -> dict:
    return {
        "model": f"af-local/{model}",
        "plugins": ["-opencode.provider.ollama", "-opencode.provider.lmstudio", "-opencode.provider.vllm"],
        "providers": {"af-local": {
            "name": "AgentForge local relay",
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "loopback-only", "encoding": "none"},
            "models": {model: {
                "name": model, "modelID": model,
                "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
                "limit": {"context": context, "output": 1024},
                "compatibility": {"maxTokensField": "max_tokens", "supportsPromptCacheKey": False},
            }},
        }},
        "permissions": [
            {"action": "*", "resource": "*", "effect": "deny"},
            *(
                {"action": action, "resource": prefix + path, "effect": "allow"}
                for action, paths in (("read", read_paths), ("edit", write_paths))
                for path in paths for prefix in ("/workspace/", "")
            ),
        ],
    }


def connection_error(line: bytes) -> bool:
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return False
    if not isinstance(event, dict) or event.get("type") not in ("error", "turn.failed"):
        return False
    error = event.get("error")
    if isinstance(error, str):
        return error.startswith("ECONNREFUSED:")
    if not isinstance(error, dict):
        return False
    data = error.get("data")
    data = data if isinstance(data, dict) else {}
    return any(item.get("code") == "ECONNREFUSED" or (
        isinstance(item.get("message"), str) and item["message"].startswith("ECONNREFUSED:")
    ) for item in (error, data))


def run(model: str, prompt: str, context: str, *, read_paths=("result.txt",), write_paths=("result.txt",)) -> int:
    home = Path("/tmp/agentforge")
    home.mkdir(mode=0o700)
    config_dir = home / ".config" / "opencode"
    config_dir.mkdir(parents=True)
    env = {
        "HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin",
        "XDG_CONFIG_HOME": str(config_dir.parent), "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_DATA_HOME": str(home / "data"), "XDG_STATE_HOME": str(home / "state"),
        "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_TELEMETRY": "1",
    }
    bridge_event("bridge_starting")
    bridge = subprocess.Popen([sys.executable, str(BRIDGE), "0"], stderr=subprocess.PIPE, env=env)
    drain = None
    try:
        startup = bridge.stderr.readline(16).strip()
        if not startup.isdigit() or not 1 <= int(startup) <= 65535:
            print("AF03_BRIDGE failed", file=sys.stderr, flush=True)
            return 3
        port = int(startup)
        print("AF03_BRIDGE ready", file=sys.stderr, flush=True)

        def drain_bridge() -> None:
            pending = bytearray()
            while chunk := bridge.stderr.read1(4096):
                # The child emits fixed metadata. Lines from an older or broken
                # helper (including tracebacks) never enter the diagnostic channel.
                pending.extend(chunk)
                while (index := pending.find(b"\n")) >= 0:
                    line = bytes(pending[:index + 1])
                    del pending[:index + 1]
                    if len(line) <= 256 and line.startswith(EVENT_PREFIX):
                        sys.stderr.buffer.write(line)
                        sys.stderr.buffer.flush()
                if len(pending) > 256:
                    pending.clear()

        drain = Thread(target=drain_bridge, daemon=True)
        drain.start()
        settings = config(model, port, int(context), read_paths=read_paths, write_paths=write_paths)
        (config_dir / "opencode.json").write_text(json.dumps(settings), encoding="utf-8")
        refused = False
        bridge_event("provider_started")
        with subprocess.Popen(
            ["/usr/local/bin/opencode", "run", "--standalone", "--format", "json",
             "--model", f"af-local/{model}", "--", prompt],
            cwd="/workspace", env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as worker:
            try:
                for line in provider_events(worker.stdout):
                    if line is None:
                        bridge_event("provider_event_omitted")
                        continue
                    refused |= connection_error(line)
                    sys.stderr.buffer.write(b"AF03_EVENT " + base64.b64encode(line) + b"\n")
                    sys.stderr.buffer.flush()
            except ValueError:
                worker.kill()
                status = worker.wait()
                print(f"AF03_PROVIDER_EXIT {status}", file=sys.stderr, flush=True)
                bridge_event("provider_event_limit")
                return 3
            status = worker.wait()
            if status and refused:
                # Probe only the literal approved endpoint. This records the
                # state of our bridge, never an address inferred from the error.
                with socket.socket() as check:
                    check.settimeout(1)
                    try:
                        refused = check.connect_ex(("127.0.0.1", port)) == errno.ECONNREFUSED
                    except OSError:
                        refused = False
                if refused and bridge.poll() is not None:
                    bridge_event("bridge_refused")
            print(f"AF03_PROVIDER_EXIT {status}", file=sys.stderr, flush=True)
    finally:
        requested = bridge.poll() is None
        if requested:
            bridge.terminate()
        try:
            bridge_status = bridge.wait(timeout=3)
        except subprocess.TimeoutExpired:
            bridge.kill()
            bridge_status = bridge.wait(timeout=2)
        if drain is not None:
            drain.join(timeout=1)
        bridge_event("bridge_shutdown" if requested else "bridge_exited_early", exit=bridge_status)
        bridge.stderr.close()
    return status if status or requested else 3


if __name__ == "__main__":
    sys.exit(run(*sys.argv[1:]))
