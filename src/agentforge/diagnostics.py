"""Bounded summaries of untrusted provider output and saved execution records."""

import base64
import json
import re
from pathlib import Path

from .gate_engine import redact
from .gate_spec import GateError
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
            except (ValueError, TypeError, RecursionError):
                counts["malformed"] += 1
        elif line.strip() in (b"AF03_BRIDGE ready", b"AF03_BRIDGE failed"):
            bridge = line.decode().split()[-1]
        elif re.fullmatch(rb"AF03_PROVIDER_EXIT -?\d{1,4}\s*", line):
            provider_exit = int(line.split()[-1])
        elif line.strip():
            counts["other_lines"] += 1
    return errors, counts, bridge, provider_exit


def failure_category(result, errors, provider_exit):
    if result.status in ("TIMEOUT", "INTERRUPTED"):
        return "timeout" if result.status == "TIMEOUT" else "cancelled"
    if result.status == "LIMIT" or result.process_state in ("UNCERTAIN", "NOT_STARTED"):
        return "infrastructure"
    if result.status != "EXITED":
        return "transport" if hasattr(result, "inference") else "infrastructure"
    known_model_codes = {"model_not_found", "context_length_exceeded", "invalid_model"}
    if any(item.get("code") in known_model_codes or item.get("name") == "ModelNotFoundError" for item in errors):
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
    }
