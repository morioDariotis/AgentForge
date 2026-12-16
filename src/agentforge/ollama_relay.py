"""Host-side policy and streaming for a single approved Ollama inference route."""

import http.client
import json
import re
import socket
import time
from collections.abc import Callable
from contextlib import ExitStack
from threading import Event, Thread

from .providers import loopback

CHAT_PATH = "/v1/chat/completions"
MAX_REQUEST = 128 * 1024
MAX_RESPONSE = 2 * 1024 * 1024
ALLOWED_FIELDS = frozenset({
    "model", "messages", "stream", "stream_options", "tools", "tool_choice",
    "temperature", "top_p", "max_tokens", "max_completion_tokens", "stop", "seed",
})
ROLES = ("system", "developer", "user", "assistant", "tool")
REASONING_FIELDS = ("reasoning_content", "reasoning", "reasoning_text")
MESSAGE_FIELDS = {"role", "content", "tool_calls", "tool_call_id", "name", *REASONING_FIELDS}
JSON_TYPES = {dict: "object", list: "array", str: "string", bool: "boolean",
              int: "number", float: "number", type(None): "null"}


class RelayError(ValueError):
    """Inference was denied or could not be completed within the approved bounds."""


def _message_error(index: int, role: str, rule: str, fields: list[tuple[str, object]]) -> RelayError:
    labels = [
        f"{key if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,31}', key) else '<invalid-field>'}:"
        f"{JSON_TYPES[type(value)]}"
        for key, value in fields[:8]
    ]
    return RelayError(f"Message {index} role={role} rule={rule} fields={','.join(labels)}")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RelayError("Duplicate JSON field")
        result[key] = value
    return result


def _reject_constant(_value):
    raise RelayError("Non-finite JSON value")


def validate_request(method: str, path: str, body: bytes, model: str) -> bytes:
    if method != "POST" or path != CHAT_PATH:
        raise RelayError("Only Ollama chat completions are authorized")
    if not body or len(body) > MAX_REQUEST:
        raise RelayError("Inference request exceeds the byte limit or is empty")
    try:
        payload = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise RelayError("Inference request is invalid JSON") from exc
    if not isinstance(payload, dict) or payload.keys() - ALLOWED_FIELDS:
        raise RelayError("Inference request contains an unauthorized parameter or model")
    if payload.get("model") != model:
        raise RelayError("Inference request contains an unauthorized parameter or model (approved model mismatch)")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise RelayError("Inference requires a nonempty message array")
    # Text and tool-call messages suffice for the fixture. The relay never fetches media.
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            raise _message_error(index, "invalid", "message_object", [("message", message)])
        role = message.get("role")
        if role not in ROLES:
            raise _message_error(index, "invalid", "message_role", [("role", role)])
        unknown = message.keys() - MESSAGE_FIELDS
        if unknown:
            raise _message_error(index, role, "message_fields", [(key, message[key]) for key in sorted(unknown)])
        if message.get("content") is not None and not isinstance(message["content"], str):
            raise _message_error(index, role, "text_content", [("content", message["content"])])
        reasoning = [(key, message[key]) for key in REASONING_FIELDS if key in message]
        if reasoning:
            if role != "assistant" or len(reasoning) != 1 or not isinstance(reasoning[0][1], str):
                raise _message_error(index, role, "assistant_text_reasoning", reasoning)
            key, value = reasoning[0]
            del message[key]
            message["reasoning_content"] = value
        if "tool_calls" in message:
            calls = message["tool_calls"]
            if role != "assistant" or not isinstance(calls, list) or not all(
                isinstance(call, dict) and call.keys() == {"id", "type", "function"}
                and isinstance(call["id"], str) and call["type"] == "function"
                and isinstance(call["function"], dict) and call["function"].keys() == {"name", "arguments"}
                and all(isinstance(part, str) for part in call["function"].values()) for call in calls
            ):
                raise _message_error(index, role, "function_tool_calls", [("tool_calls", calls)])
        if (role == "tool" or "tool_call_id" in message) and (
            role != "tool" or not isinstance(message.get("tool_call_id"), str)
        ):
            raise _message_error(index, role, "tool_result_id", [("tool_call_id", message.get("tool_call_id"))])
    if "stream" in payload and type(payload["stream"]) is not bool:
        raise RelayError("Invalid streaming flag")
    for key in ("max_tokens", "max_completion_tokens"):
        if key in payload and (type(payload[key]) is not int or not 1 <= payload[key] <= 4096):
            raise RelayError("Token limit exceeds the approved bound")
    if "max_tokens" not in payload and "max_completion_tokens" not in payload:
        payload["max_tokens"] = 4096
    try:
        encoded = json.dumps(payload, allow_nan=False, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    except (ValueError, RecursionError) as exc:
        raise RelayError("Inference parameters could not be encoded") from exc
    if len(encoded) > MAX_REQUEST:
        raise RelayError("Normalized inference request exceeds the byte limit")
    return encoded


def relay_chat(
    endpoint: str, model: str, method: str, path: str, body: bytes, *,
    timeout: float, cancel: Event, start: Callable[[str], None], write: Callable[[bytes], None],
    observe: Callable[[str, int], None] | None = None,
    cleanup_failure: Callable[[str, Exception], None] | None = None,
    phase: Callable[[str], None] = lambda _: None,
) -> int:
    """Stream Ollama bytes to a trusted sink. Errors contain no upstream response body."""
    host, port = loopback(endpoint)
    approved = validate_request(method, path, body, model)
    return exchange_chat(host, port, CHAT_PATH, approved, timeout=timeout, cancel=cancel, start=start,
                         write=write, observe=observe, cleanup_failure=cleanup_failure, phase=phase)


def exchange_chat(
    host, port, path, body, *, timeout, cancel, start, write, observe=None,
    cleanup_failure=None, phase=lambda _: None, authorization=None,
):
    """Transport for already validated Chat Completions requests. No redirects or retries."""
    provider = "OpenAI-compatible provider" if authorization is not None else "Ollama"
    if observe:
        observe("authorized", 1)
    if not 0 < timeout <= 300:
        raise RelayError("Invalid inference timeout")
    deadline = time.monotonic() + timeout

    def remaining() -> float:
        budget = deadline - time.monotonic()
        if cancel.is_set() or budget <= 0:
            raise RelayError("Inference cancelled or timed out")
        return budget

    connector = http.client.HTTPSConnection if authorization is not None else http.client.HTTPConnection
    connection = connector(host, port, timeout=min(remaining(), 5))
    done = Event()
    watcher = None
    response_scope = ExitStack()
    failed = False
    try:
        phase("upstream.connect")
        connection.connect()
        phase("upstream.exchange")
        transport = connection.sock
        if transport is None:
            raise RelayError(f"{provider} connection did not expose a socket")

        def interrupt() -> None:
            while not done.wait(timeout=0.1):
                if cancel.is_set() or time.monotonic() >= deadline:
                    try:
                        transport.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return

        watcher = Thread(target=interrupt, daemon=True)
        watcher.start()
        transport.settimeout(remaining())
        if observe:
            observe("forwarded", 1)
        headers = {"Content-Type": "application/json"}
        if authorization is not None:
            headers["Authorization"] = "Bearer " + authorization
        connection.request("POST", path, body=body, headers=headers)
        transport.settimeout(remaining())
        response = response_scope.enter_context(connection.getresponse())
        if observe:
            observe("http_status", response.status)
        if response.status != 200:
            raise RelayError(f"{provider} returned HTTP {response.status}")
        kind = response.headers.get_content_type()
        if kind not in ("application/json", "text/event-stream"):
            raise RelayError(f"{provider} returned an unsupported content type")
        if response.length is not None and response.length > MAX_RESPONSE:
            raise RelayError(f"{provider} response exceeds the byte limit")
        remaining()
        start(kind)
        size = 0
        while True:
            transport.settimeout(remaining())
            block = response.read1(min(8192, MAX_RESPONSE + 1 - size))
            remaining()
            if not block:
                if response.length:
                    raise RelayError(f"{provider} response ended before its declared length")
                return size
            size += len(block)
            if size > MAX_RESPONSE:
                raise RelayError(f"{provider} response exceeds the byte limit")
            write(block)
            if response.length == 0:
                return size
    except (OSError, http.client.HTTPException) as exc:
        failed = True
        reason = "Inference cancelled or timed out" if cancel.is_set() or time.monotonic() >= deadline else (
            f"{provider} transport failed"
        )
        raise RelayError(reason) from exc
    except BaseException:
        failed = True
        raise
    finally:
        done.set()
        cleanup_errors = []
        for operation, resource in (("upstream.response_close", response_scope), ("upstream.close", connection)):
            try:
                resource.close()
            except (OSError, ValueError) as exc:
                cleanup_errors.append((operation, exc))
        if watcher is not None and watcher.ident is not None:
            try:
                watcher.join(timeout=1)
                if watcher.is_alive():
                    raise RuntimeError(f"{provider} cancellation watcher did not stop")
            except (OSError, RuntimeError) as exc:
                cleanup_errors.append(("upstream.watcher_join", exc))
        if cleanup_failure is not None:
            for operation, exc in cleanup_errors:
                cleanup_failure(operation, exc)
        if cleanup_errors and not failed:
            raise RelayError(f"{provider} transport cleanup failed") from cleanup_errors[0][1]
