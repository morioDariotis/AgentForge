"""Operator-only local compatibility probe. Parse one synthetic turn without executing any tools."""

import argparse
import sys
from threading import Event

from .development_session import LOCAL_RELAY
from .local_model_identity import observe_identity
from .native_limits import RESPONSE_BYTES, request_budget
from .native_worker import (
    WorkerStop,
    completion,
    initial_messages,
    normalize,
    packed,
    request_bytes,
    strict_json,
)
from .ollama_relay import CHAT_PATH, RelayError, relay_chat

MODELS = ("qwen3.5:9b", "qwen3.6:35b")
FIELDS = frozenset(("id", "object", "created", "model", "system_fingerprint", "choices", "usage", "debug_info",
                    "message", "index", "finish_reason", "logprobs", "role", "content", "reasoning",
                    "reasoning_content", "tool_calls", "type", "function", "name", "arguments"))


def describe(value):
    if not isinstance(value, dict):
        return {"type": type(value).__name__}
    return {"fields": {key: type(value[key]).__name__ for key in sorted(value.keys() & FIELDS)},
            "other_fields": len(value.keys() - FIELDS)}


def inspect(raw, model):
    report = {}
    try:
        report["response"] = describe(strict_json(raw))
        choice, message, usage = completion(raw, model)
        calls = message.get("tool_calls")
        finish = choice.get("finish_reason")
        report.update(choice=describe(choice), message=describe(message), usage=usage,
                      finish_reason=finish if finish in (None, "stop", "length", "tool_calls") else "other",
                      call_count=len(calls) if isinstance(calls, list) else None)
        if isinstance(calls, list):
            report["calls"] = [
                {"call": describe(call), "function": describe(call.get("function") if isinstance(call, dict) else None)}
                for call in calls[:4]
            ]
        batch = normalize(choice, message, set(), 1)
        report["id_normalized"] = any(call["id"] != original.get("id")
                                      for (call, _, _), original in zip(batch, calls, strict=True))
        report["rule"] = None
    except WorkerStop as exc:
        report["rule"] = str(exc)
    except (ValueError, RecursionError):
        report["rule"] = "invalid_response"
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, choices=MODELS)
    parser.add_argument("--digest", required=True, help="Reviewed local model SHA-256 without a prefix")
    args = parser.parse_args()
    try:
        identity = observe_identity(LOCAL_RELAY, args.model)
        if identity.digest != args.digest:
            raise RelayError("Local model digest differs from the approved digest")
        if not sys.stdin.isatty():
            raise RelayError("Run the consent prompt in an interactive terminal")
        consent = f"PROBE {identity.model} {identity.digest}"
        print(f"Ollama {identity.version}. One local inference request, synthetic fixture, no tools executed.")
        if input(f"Type {consent} to authorize: ") != consent:
            raise RelayError("Probe declined")
        if observe_identity(LOCAL_RELAY, args.model) != identity:
            raise RelayError("Local model identity changed during consent")
        prompt = packed({"task": "probe", "objective": "Read the synthetic fixture input.txt using read_file.",
                         "acceptance": ["Use exactly one read_file call."], "purpose": "Inspect fixture", "context": []})
        body = request_bytes(args.model, initial_messages(prompt, ("input.txt",), (), {"input.txt": 0}))
        if len(body) > request_budget(identity.context_length):
            raise RelayError("Probe exceeds the model context budget")
        raw = bytearray()

        def capture(data):
            raw.extend(data[:RESPONSE_BYTES + 1 - len(raw)])

        size = relay_chat(LOCAL_RELAY, args.model, "POST", CHAT_PATH, body, timeout=180, cancel=Event(),
                          start=lambda _: None, write=capture)
        report = {"rule": "response_limit"} if size > RESPONSE_BYTES else inspect(raw, args.model)
        print(packed(report).decode("ascii"))
        return 3 if report["rule"] else 0
    except (RelayError, EOFError) as exc:
        print(str(exc), file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
