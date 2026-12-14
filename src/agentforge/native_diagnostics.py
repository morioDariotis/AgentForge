"""Bounded observations from the trusted native worker, never model-authored text."""

import json

from .native_limits import MAX_BATCH, MAX_TURNS, REQUEST_BYTES
from .native_tools import SCHEMAS
from .native_worker import CORRECTIONS, MODEL_FAILURES, RESOURCE_FEEDBACK

PREFIX = b"AF058_NATIVE "
TERMINALS = MODEL_FAILURES | RESOURCE_FEEDBACK.keys() | {
    "finished", "mandatory_context_limit", "invalid_response", "response_limit", "tool_response_limit",
    "filesystem_error", "relay_protocol", "relay_failure",
}
TOOL_ERRORS = {
    "unknown_tool", "invalid_arguments", "scope", "missing_file", "unsafe_file", "filesystem_error",
    "workspace_limit", "file_limit", "invalid_text", "invalid_range", "response_limit", "missing_match",
    "ambiguous_match", "skipped",
}
NUMBERS = {"model_ms": 600_000, "tool_ms": 600_000, "prompt_tokens": 1_000_000, "completion_tokens": 1_000_000}


def _request_measure(value):
    if not isinstance(value, list) or len(value) != 5:
        return False
    bounds = (262_144, REQUEST_BYTES, 262_144, 262_144, MAX_TURNS)
    if not all(type(number) is int and 0 <= number <= bound for number, bound in zip(value, bounds, strict=True)):
        return False
    size, _, retained, reclaimed, removed = value
    return retained <= size and (not reclaimed or removed > 0)


def _event(item):
    if not isinstance(item, dict):
        return None
    if item.keys() == {"terminal"}:
        reason = item["terminal"]
        return item if isinstance(reason, str) and reason in TERMINALS else None
    if item.keys() == {"terminal", "context"}:
        measure = item["context"]
        return item if (item["terminal"] in ("mandatory_context_limit", "context_limit")
                        and _request_measure(measure) and measure[0] > measure[1]) else None
    turn, tool, error = (item.get(key) for key in ("turn", "tool", "error"))
    if (item.keys() - {"turn", "tool", "error", "protocol", "corrected", "operations", "request", *NUMBERS}
            or type(turn) is not int or not 1 <= turn <= MAX_TURNS
            or tool is not None and (not isinstance(tool, str) or tool not in (*SCHEMAS, "unknown"))
            or error is not None and (not isinstance(error, str) or error not in TOOL_ERRORS)):
        return None
    if "request" in item and (not _request_measure(item["request"]) or item["request"][0] > item["request"][1]):
        return None
    if "protocol" in item and (not isinstance(item["protocol"], str) or item["protocol"] not in CORRECTIONS
                               or item.keys() & {"tool", "error", "operations"}):
        return None
    if "corrected" in item and ("protocol" not in item or type(item["corrected"]) is not bool):
        return None
    if "operations" in item:
        batch = item["operations"]
        if (item.keys() & {"tool", "error", "tool_ms"} or not isinstance(batch, list) or not 2 <= len(batch) <= MAX_BATCH
                or not all(isinstance(op, dict) and op.keys() == {"tool", "error", "tool_ms"}
                           and isinstance(op["tool"], str) and op["tool"] in SCHEMAS
                           and (op["error"] is None or isinstance(op["error"], str) and op["error"] in TOOL_ERRORS)
                           and type(op["tool_ms"]) is int and 0 <= op["tool_ms"] <= NUMBERS["tool_ms"] for op in batch)):
            return None
    if any(type(value) is not int or not 0 <= value <= NUMBERS[key]
           for key, value in item.items() if key in NUMBERS):
        return None
    return item


def operations(turn):
    return turn.get("operations", [turn] if turn.get("tool") else [])


def native_events(stderr):
    events = []
    for line in stderr[:65_536].split(b"\n"):
        if not (line.startswith(PREFIX) and len(line) <= 511):
            continue
        try:
            item = _event(json.loads(line[len(PREFIX):]))
        except (ValueError, RecursionError):
            item = None
        if item is None or len(events) >= MAX_TURNS + 1:
            return []
        events.append(item)
    return events


def native_summary(events):
    if not isinstance(events, list) or not 0 < len(events) <= MAX_TURNS + 1:
        return None
    sanitized = [_event(item) for item in events]
    if any(item is None for item in sanitized):
        return None
    reason = sanitized[-1].get("terminal")
    turns = sanitized[:-1] if reason else sanitized
    if [turn.get("turn") for turn in turns] != list(range(1, len(turns) + 1)):
        return None
    calls, failures = {}, {}
    tool_rows = [item for turn in turns for item in operations(turn)]
    for row in tool_rows:
        if row.get("error") != "skipped":
            tool = row["tool"]
            calls[tool] = calls.get(tool, 0) + 1
        if (error := row.get("error")) and error != "skipped":
            failures[error] = failures.get(error, 0) + 1
    totals = {key: sum(turn[key] for turn in turns) if turns and all(key in turn for turn in turns) else None
              for key in ("model_ms", "prompt_tokens", "completion_tokens")}
    calls_with_timing = [row for row in tool_rows if row.get("error") != "skipped"]
    totals["tool_ms"] = (sum(turn["tool_ms"] for turn in calls_with_timing)
                         if calls_with_timing and all("tool_ms" in turn for turn in calls_with_timing) else None)
    measured = [row["request"] for row in turns if "request" in row]
    context = sanitized[-1].get("context")
    all_measures = [*measured, *([context] if context else [])]
    metrics = {}
    if all_measures and len(measured) == len(turns):
        metrics = {"request_bytes_initial": all_measures[0][0], "request_bytes_peak": max(
                   (item[0] for item in measured), default=0), "retained_history_bytes": all_measures[-1][2],
                   "compactions": sum(item[4] > 0 for item in all_measures),
                   "context_bytes_reclaimed": sum(item[3] for item in all_measures), "context_exhausted": context}
    return {"events": sanitized, "terminal": reason, "calls": calls, "failures": failures,
            "turns": len(turns), "batches": sum("operations" in turn for turn in turns),
            "skipped": sum(row.get("error") == "skipped" for row in tool_rows),
            "corrections": sum(turn.get("corrected", False) for turn in turns), **totals, **metrics}
