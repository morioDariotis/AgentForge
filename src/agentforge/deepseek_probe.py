"""Three-request Flash compatibility probe using fixed synthetic context."""

import argparse
import json
import sys
from getpass import getpass
from threading import Event

from .gate_spec import GateError, fingerprint
from .inference import (
    LOCAL_ENDPOINT,
    InferencePolicy,
    InferenceSession,
    PaidModel,
    SpendLimit,
)
from .ollama_relay import CHAT_PATH, RelayError

TOOLS = [{"type": "function", "function": {"name": "read_marker",
          "description": "Return a fixed synthetic marker", "parameters": {"type": "object", "properties": {}}}}]
ARCHITECT = 'Return only the JSON object {"probe":"ready"} with no markdown.'
CODING = "Call read_marker exactly once with no arguments, then return only the marker as plain text."
MARKER = "AF071_FLASH_OK"
MODEL = "deepseek-flash"


def policy(input_rate, output_rate):
    models = tuple(PaidModel(role=role, model=MODEL, input_ceiling=1_048_576, output_ceiling=256,
                            input_micros_per_million=input_rate, output_micros_per_million=output_rate,
                            token_field="max_tokens", protocol="deepseek-flash-non-thinking")
                   for role in ("architect", "implementation"))
    return InferencePolicy(mode="CLOUD", endpoint="https://api.deepseek.com", paid=models,
                           budget=SpendLimit(micros=1_000_000, tokens=3_146_496, requests=3, seconds=120))


def stream_choices(data, identity):
    chunks = [json.loads(line[5:]) for line in data.splitlines()
              if line.startswith(b"data:") and line[5:].strip() != b"[DONE]"]
    if not chunks or any(chunk["model"] != identity for chunk in chunks):
        raise GateError("The bridge returned an unexpected model")
    return [choice for chunk in chunks for choice in chunk["choices"]]


def probe(session, cancel):
    def request(role, messages, *, stream):
        identity = session.policy.route_identity(role)
        payload = {"model": identity.model, "messages": messages, "stream": stream, "max_tokens": 256}
        if stream:
            payload.update(tools=TOOLS, tool_choice="auto")
        mime, data = [], bytearray()
        session.exchange(identity, role, LOCAL_ENDPOINT, identity.model, "POST", CHAT_PATH, json.dumps(payload).encode(),
                         timeout=30, cancel=cancel, start=mime.append, write=data.extend)
        if mime != ["text/event-stream" if stream else "application/json"]:
            raise GateError("The provider returned an unexpected response format")
        if stream:
            return stream_choices(data, identity.model)
        row = json.loads(data)
        if row["model"] != identity.model:
            raise GateError("The bridge returned an unexpected architect model")
        choice, = row["choices"]
        return choice

    architect = request("architect", [{"role": "user", "content": ARCHITECT}], stream=False)
    if architect["finish_reason"] != "stop" or json.loads(architect["message"]["content"]) != {"probe": "ready"}:
        raise GateError("Unexpected architect response")
    messages = [{"role": "user", "content": CODING}]
    chunks = request("implementation", messages, stream=True)
    call = {"id": None, "type": "function", "function": {"name": "", "arguments": ""}}
    for choice in chunks:
        for delta in choice["delta"].get("tool_calls", ()):
            if delta["index"] != 0 or delta.get("id") and call["id"]:
                raise GateError("The probe permits one synthetic tool call")
            call["id"] = delta.get("id", call["id"])
            for key, part in delta.get("function", {}).items():
                call["function"][key] += part
    if (chunks[-1]["finish_reason"] != "tool_calls" or not call["id"] or call["function"]["name"] != "read_marker"
            or json.loads(call["function"]["arguments"]) != {}):
        raise GateError("Unexpected synthetic tool call")
    messages.extend(({"role": "assistant", "content": None, "tool_calls": [call]},
                     {"role": "tool", "tool_call_id": call["id"], "content": MARKER}))
    chunks = request("implementation", messages, stream=True)
    if (chunks[-1]["finish_reason"] != "stop"
            or "".join(choice["delta"].get("content") or "" for choice in chunks).strip() != MARKER):
        raise GateError("The final response did not confirm the synthetic tool result")
    if any(row["state"] != "reported" for row in session.ledger.summary()["requests"]):
        raise GateError("The provider did not report complete usage")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paid", action="store_true", help="Enable the separately authorized synthetic probe")
    parser.add_argument("--input-micros-per-million", type=int, required=True)
    parser.add_argument("--output-micros-per-million", type=int, required=True)
    args = parser.parse_args()
    if not args.paid or not sys.stdin.isatty():
        parser.error("Use an interactive terminal and separate paid authorization")
    approved = policy(args.input_micros_per_million, args.output_micros_per_million)
    digest = fingerprint(approved)
    print(approved.model_dump_json(indent=2))
    print("Three synthetic requests, no repository data. Type the exact digest to authorize paid inference.")
    if input(digest + "\n> ").strip() != digest:
        return 2
    session = InferenceSession(approved, getpass("DeepSeek API key: "))
    try:
        probe(session, Event())
    except (ValueError, KeyError, TypeError, IndexError, RelayError):
        print("Compatibility probe failed. Check the sanitized ledger; no automatic retry was made.", file=sys.stderr)
        return 3
    finally:
        print(json.dumps(session.ledger.summary(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
