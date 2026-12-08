"""Run the pinned Linux provider and keep its events off the duplex protocol."""

import base64
import json
import subprocess
import sys
from pathlib import Path
from threading import Thread

BRIDGE = Path(__file__).with_name("container_bridge.py")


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
            while chunk := bridge.stderr.read1(4096):
                sys.stderr.buffer.write(chunk)
                sys.stderr.buffer.flush()

        drain = Thread(target=drain_bridge, daemon=True)
        drain.start()
        settings = config(model, port, int(context), read_paths=read_paths, write_paths=write_paths)
        (config_dir / "opencode.json").write_text(json.dumps(settings), encoding="utf-8")
        with subprocess.Popen(
            ["/usr/local/bin/opencode", "run", "--standalone", "--format", "json",
             "--model", f"af-local/{model}", "--", prompt],
            cwd="/workspace", env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
        ) as worker:
            while line := worker.stdout.readline(8193):
                if len(line) > 8192:
                    worker.kill()
                    return 3
                sys.stderr.buffer.write(b"AF03_EVENT " + base64.b64encode(line) + b"\n")
                sys.stderr.buffer.flush()
            status = worker.wait()
            print(f"AF03_PROVIDER_EXIT {status}", file=sys.stderr, flush=True)
            return status
    finally:
        if bridge.poll() is None:
            bridge.terminate()
        bridge.wait(timeout=3)
        if drain is not None:
            drain.join(timeout=1)
        bridge.stderr.close()


if __name__ == "__main__":
    sys.exit(run(*sys.argv[1:]))
