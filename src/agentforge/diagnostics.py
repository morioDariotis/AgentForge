"""Bounded summaries of untrusted provider output and saved execution records."""

import base64
import errno
import json
import re
from pathlib import Path

from .gate_engine import redact
from .gate_spec import GateError
from .native_diagnostics import native_summary
from .repository import _directory, _entry

_PRIVATE = re.compile(r"(?i)authorization|cookie|headers?|request.?body|password|credential|bearer|"
                      r"api.?key|secret|access.?token|://|[{}\[\]<>\r\n]")
_CATEGORIES = {
    "transport": "Inspect the local relay and attached protocol before retrying.",
    "model": "Inspect the approved model, context configuration and local inventory.",
    "provider": "Inspect the saved provider error and local OpenCode configuration before retrying.",
    "infrastructure": "Check the local toolchain, containment and resource lifecycle.",
    "implementation": "Review the candidate and its independently verified gate evidence.",
    "cancelled": "Review the stopped attempt before authorizing a replacement.",
    "timeout": "Inspect elapsed time and lifecycle evidence before authorizing another attempt.",
    "completed": "Read the independently verified candidate and gate results.",
}
BRIDGE_EVENTS = {
    "bridge_starting": (), "provider_started": (), "provider_event_limit": (), "provider_event_omitted": (),
    "bridge_refused": (),
    "bridge_shutdown": ("exit",), "bridge_exited_early": ("exit",), "bridge_failed": (),
    "route_rejected": ("status",), "client_disconnected": ("sequence",), "request": ("sequence",),
    "relay_failed": ("sequence", "status"), "response_written": ("sequence",), "response_incomplete": ("sequence",),
}
ERROR_MESSAGES = {
    "ECONNREFUSED": "Provider reported a refused connection",
    "model_not_found": "Provider could not resolve the model",
    "invalid_model": "Provider rejected the model",
    "context_length_exceeded": "Provider rejected the context length",
    "output_limit": "Provider reached its output limit",
    "tool_failure": "OpenCode reported a tool failure",
}
MODEL_ERROR_NAMES = {"ModelNotFoundError": "model_not_found", "ContextOverflowError": "context_length_exceeded"}


def safe_text(value, limit=320):
    if not isinstance(value, str) or not value.strip():
        return None
    clean = redact(value)
    if clean != value or _PRIVATE.search(value) or any(not char.isprintable() for char in value):
        return "[withheld]"
    return value[:limit]


def summarize_error(row):
    error = row.get("error")
    if isinstance(error, str):
        error = {"message": error}
    if not isinstance(error, dict):
        return {"type": "error", "capture": "missing" if error is None else "malformed"}
    data = error.get("data")
    data = data if isinstance(data, dict) else {}
    summary = {"type": "error"}
    truncated = False
    for key, limit in (("name", 80), ("code", 80), ("message", 320)):
        raw = error.get(key, data.get(key))
        value = safe_text(raw, limit)
        if value is not None:
            summary[key] = value
            truncated |= value != "[withheld]" and len(raw) > limit
    for status in (error.get("http_status"), error.get("status"), error.get("statusCode"), data.get("statusCode")):
        if type(status) is int and 100 <= status <= 599:
            summary["http_status"] = status
            break
    provider = error.get("providerID", data.get("providerID"))
    if isinstance(provider, str) and provider != "af-local" or error.get("routing") == "unexpected-provider":
        summary["routing"] = "unexpected-provider"
    summary["capture"] = "truncated" if truncated else "captured" if len(summary) > 1 else "missing"
    return summary


def attached_events(stderr):
    errors = []
    counts = dict.fromkeys(("malformed", "oversized", "truncated", "omitted", "other_lines"), 0)
    bridge, provider_exit = "unknown", None
    if len(stderr) > 65_536:
        counts["truncated"] += 1
    for line in stderr[:65_536].splitlines(keepends=True):
        if line.startswith(b"AF03_EVENT "):
            if not line.endswith(b"\n"):
                counts["truncated"] += 1
                continue
            if len(line) > 11_000:
                counts["oversized"] += 1
                continue
            try:
                payload = base64.b64decode(line[11:].strip(), validate=True)
                if len(payload) > 8192:
                    counts["oversized"] += 1
                    continue
                row = json.loads(payload)
                if not isinstance(row, dict) or not isinstance(row.get("type"), str):
                    raise TypeError("Invalid event")
                if row["type"] in ("error", "turn.failed"):
                    if len(errors) == 16:
                        counts["omitted"] += 1
                    else:
                        errors.append(summarize_error(row))
                elif isinstance(part := row.get("part"), dict):
                    state = part.get("state")
                    code = None
                    if row["type"] == "tool_use" and isinstance(state, dict) and state.get("status") == "error":
                        code = "tool_failure"
                    if row["type"] == "step_finish" and part.get("reason") in ("length", "max_tokens"):
                        code = "output_limit"
                    if code and len(errors) < 16:
                        errors.append({"type": "error", "code": code, "capture": "captured"})
            except (ValueError, TypeError, RecursionError):
                counts["malformed"] += 1
        elif line.strip() in (b"AF03_BRIDGE ready", b"AF03_BRIDGE failed"):
            bridge = line.decode().split()[-1]
        elif re.fullmatch(rb"AF03_PROVIDER_EXIT -?\d{1,4}\s*", line):
            provider_exit = int(line.split()[-1])
        elif line.strip() and not line.startswith(b"AF05_BRIDGE "):
            counts["other_lines"] += 1
    return errors, counts, bridge, provider_exit


def _bridge_event(value):
    if not isinstance(value, dict) or not isinstance(name := value.get("event"), str) or name not in BRIDGE_EVENTS:
        return None
    keys = BRIDGE_EVENTS[name]
    if set(value) - {"event", *keys}:
        return None
    bounds = {"sequence": (1, 13), "exit": (-255, 255), "status": (400, 599)}
    if any(type(value[key]) is not int or not bounds[key][0] <= value[key] <= bounds[key][1]
           for key in value if key != "event") or set(keys) - value.keys() and name != "client_disconnected":
        return None
    return value


def bridge_events(stderr):
    result = []
    for line in stderr[:65_536].splitlines(keepends=True):
        if len(result) >= 72:
            break
        if not (line.startswith(b"AF05_BRIDGE ") and len(line) <= 256 and line.endswith(b"\n")):
            continue
        try:
            event = _bridge_event(json.loads(line[12:]))
        except (ValueError, RecursionError):
            continue
        if event is not None:
            result.append(event)
    return result


def persisted_provider_errors(errors):
    """Export only known meanings and numeric metadata from provider-owned events."""
    result = []
    for item in errors:
        summary = {"type": "error", "capture": item["capture"]}
        for key in ("http_status", "routing"):
            if key in item:
                summary[key] = item[key]
        code = item.get("code")
        if (item.get("message") or "").startswith("ECONNREFUSED:"):
            code = "ECONNREFUSED"
        code = MODEL_ERROR_NAMES.get(item.get("name"), code)
        if code in ERROR_MESSAGES:
            summary.update(code=code, message=ERROR_MESSAGES[code])
        elif item.get("message") == "[withheld]":
            summary["message"] = "[withheld]"
        elif item["capture"] in ("captured", "truncated"):
            summary["message"] = "Provider reported an unclassified error"
        result.append(summary)
    return result


def compact_line(line: bytes) -> bytes:
    """Keep bounded control and diagnostic observations, drop provider prose and arguments."""
    if re.fullmatch(rb"AF03_(?:PROVIDER_EXIT -?\d{1,4}|BRIDGE (?:ready|failed))\r?\n", line):
        return line
    if line.startswith(b"AF05_BRIDGE ") and bridge_events(line):
        return line
    if line.startswith(b"AF058_NATIVE ") and len(line) <= 512:
        return line  # The native summary reader validates every field before persistence.
    if not line.startswith(b"AF03_EVENT "):
        return b""
    try:
        body = base64.b64decode(line[11:].strip(), validate=True)
        if len(body) > 8192:
            raise ValueError("Oversized provider event")
        event = json.loads(body)
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise TypeError("Malformed provider event")
    except (ValueError, TypeError, RecursionError):
        return b"AF03_EVENT invalid\n"
    part = event.get("part")
    part = part if isinstance(part, dict) else {}
    if event["type"] == "step_finish":
        tokens = part.get("tokens")
        tokens = tokens if isinstance(tokens, dict) else {}
        counts = {key: tokens[key] for key in ("input", "output", "input_tokens", "output_tokens")
                  if type(tokens.get(key)) is int and 0 <= tokens[key] <= 1_000_000}
        finish = {"tokens": counts}
        if part.get("reason") in ("length", "max_tokens"):
            finish["reason"] = part["reason"]
        event = {"type": "step_finish", "part": finish}
    elif event["type"] in ("error", "turn.failed"):
        summary, = persisted_provider_errors([summarize_error(event)])
        event = {"type": "error", "error": summary}
    elif event["type"] == "tool_use" and isinstance(state := part.get("state"), dict) and state.get("status") == "error":
        event = {"type": "tool_use", "part": {"state": {"status": "error"}}}
    else:
        return b""
    return b"AF03_EVENT " + base64.b64encode(json.dumps(event, separators=(",", ":")).encode("ascii")) + b"\n"


def provider_connection_fault(result, errors, lifecycle, provider_exit):
    inference = getattr(result, "inference", {})
    forwarded, completed = inference.get("forwarded"), inference.get("completed")
    if (result.process_state != "COMPLETED" or result.exit_code is None
            or getattr(result, "upstream_state", None) != "SETTLED" or type(forwarded) is not int
            or forwarded != completed or forwarded != getattr(result, "upstream_finished", None)):
        return None
    pipes = getattr(result, "pipe_cleanup", {})
    if any(pipes.get(name) != "closed" for name in ("stdin", "stdout", "stderr")):
        return None
    failures = getattr(result, "failures", ())
    if (result.status == "ERROR" and len(failures) == 1 and not errors
            and failures[0].get("operation") == "upstream.connect"
            and (failures[0].get("errno") in (errno.ECONNREFUSED, 10061) or failures[0].get("winerror") == 10061)
            and inference.get("authorized") == inference.get("received") == forwarded + 1):
        return "host-relay-refused"
    observed = {event["event"] for event in lifecycle}
    if (result.status == "EXITED" and result.exit_code != 0 and provider_exit and not failures and forwarded > 0
            and {"bridge_refused", "bridge_exited_early"} <= observed and errors and all(
                not item.get("routing") and item.get("name") not in MODEL_ERROR_NAMES
                and item.get("code") in (None, "ECONNREFUSED") and (
                    item.get("code") == "ECONNREFUSED" or (item.get("message") or "").startswith("ECONNREFUSED:")
                )
                for item in errors
            )):
        return "local-bridge-unavailable"
    return None


def failure_category(result, errors, provider_exit):
    if result.status in ("TIMEOUT", "INTERRUPTED"):
        return "timeout" if result.status == "TIMEOUT" else "cancelled"
    if result.status == "LIMIT" or result.process_state in ("UNCERTAIN", "NOT_STARTED"):
        return "infrastructure"
    if "approved model mismatch" in result.detail:
        return "model"
    if result.status != "EXITED":
        return "transport" if hasattr(result, "inference") else "infrastructure"
    known_model_codes = {"model_not_found", "context_length_exceeded", "invalid_model", "output_limit"}
    if any(item.get("code") in known_model_codes or item.get("name") in MODEL_ERROR_NAMES for item in errors):
        return "model"
    if errors or provider_exit:
        return "provider"
    return "infrastructure" if result.exit_code else None


def action(category):
    return _CATEGORIES.get(category, "Inspect the recorded lifecycle and gate results.")


def read_record(path: Path):
    _directory(path.parent)
    entry = _entry(path, directory=False)
    if entry.st_nlink != 1 or entry.st_size > 65_536:
        raise GateError("Diagnostic record exceeds its safe read boundary")
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise GateError("Malformed diagnostic record")
    return value


def _failure_summary(value):
    if not isinstance(value, dict):
        return None
    operation = value.get("operation")
    if not isinstance(operation, str) or not re.fullmatch(r"[a-z][a-z_.]{1,39}", operation):
        return None
    frames = value.get("traceback")
    frames = frames[:5] if isinstance(frames, list) else []
    return {
        "operation": operation, "exception": safe_text(value.get("exception"), 64),
        "message": safe_text(value.get("message"), 256),
        **{key: value[key] if type(value.get(key)) is int and 0 <= value[key] <= 65_535 else None
           for key in ("errno", "winerror")},
        "traceback": [frame for frame in frames if isinstance(frame, str) and len(frame) <= 112
                      and re.fullmatch(r"[a-z_]+\.py:[1-9][0-9]{0,5} [a-zA-Z_<>]+", frame)
                      and redact(frame) == frame],
    }


def public_diagnostics(value):
    """Compatibility reader. Legacy stderr and arbitrary fields are never exported."""
    events = value.get("provider_errors")
    events = events[:16] if isinstance(events, list) else []
    errors = []
    for event in events:
        if isinstance(event, dict):
            summary = summarize_error({"error": event})
            if event.get("capture") in ("missing", "malformed", "truncated"):
                summary["capture"] = event["capture"]
            errors.append(summary)
    category = value.get("category")
    if not isinstance(category, str) or category not in _CATEGORIES:
        category = "provider" if errors or value.get("provider_exit") else (
            "completed" if value.get("status") == "EXITED" and value.get("frontend_exit") == 0 else "infrastructure"
        )
    raw_counts = value.get("inference")
    raw_counts = raw_counts if isinstance(raw_counts, dict) else {}
    counters = {field: raw_counts[field] for field in ("received", "forwarded", "completed", "authorized")
                if type(raw_counts.get(field)) is int and 0 <= raw_counts[field] <= 12}
    status = raw_counts.get("http_status")
    if isinstance(status, list):
        counters["http_status"] = [s for s in status[:12] if type(s) is int and 100 <= s <= 599]
    duration = value.get("duration_seconds")
    counts = value.get("event_counts")
    counts = counts if isinstance(counts, dict) else {}
    failures = value.get("transport_failures")
    failures = failures[:12] if isinstance(failures, list) else []
    pipes = value.get("pipe_cleanup")
    pipes = pipes if isinstance(pipes, dict) else {}
    upstream = value.get("upstream_state")
    finished = value.get("upstream_finished")
    bridge_history = value.get("bridge_events")
    bridge_history = bridge_history[:72] if isinstance(bridge_history, list) else []
    refusal = value.get("provider_connection_fault")
    return {
        "category": category, "action": action(category), "provider_errors": errors,
        "capture": {key: counts[key] for key in ("malformed", "oversized", "truncated", "omitted", "other_lines")
                    if type(counts.get(key)) is int and 0 <= counts[key] <= 65_536},
        "duration_seconds": duration if type(duration) in (float, int) and 0 <= duration <= 86_400 else None,
        "inference": counters, "transport": safe_text(value.get("transport_state"), 40),
        "cleanup": safe_text(value.get("cleanup"), 40),
        "provider_exit": value.get("provider_exit") if type(value.get("provider_exit")) is int else None,
        "frontend_exit": value.get("frontend_exit") if type(value.get("frontend_exit")) is int else None,
        "transport_failures": [summary for item in failures if (summary := _failure_summary(item)) is not None],
        "pipe_cleanup": {name: pipes[name] for name in ("stdin", "stdout", "stderr")
                         if pipes.get(name) in ("closed", "closed_with_error", "error", "missing", "unconfirmed")},
        "upstream_state": upstream if upstream in ("SETTLED", "UNCERTAIN", "UNKNOWN") else None,
        "upstream_finished": finished if type(finished) is int and 0 <= finished <= 12 else None,
        "cleanup_failure": _failure_summary(value.get("cleanup_failure")),
        "bridge_events": [event for item in bridge_history if (event := _bridge_event(item)) is not None],
        "bridge": value.get("bridge") if value.get("bridge") in ("ready", "failed", "unknown") else None,
        "provider_connection_fault": refusal if refusal in ("host-relay-refused", "local-bridge-unavailable") else None,
        "native": native_summary(value.get("native_events")),
        **{key: value[key] for key in ("diagnostic_wire_bytes", "diagnostic_omitted")
           if type(value.get(key)) is int and 0 <= value[key] <= 1_048_576},
    }
