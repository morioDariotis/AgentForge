"""Native worker limits shared by host preflight and the offline image."""

VERSION = "1.0.3"
MAX_TURNS = 12
MAX_BATCH = 4
MAX_TOOL_CALLS = 24
REQUEST_BYTES = 16_384
RESPONSE_BYTES = 65_536
OUTPUT_TOKENS = 1024
MAX_CONTEXT_TOKENS = 16_384
CONTEXT_RESERVE = OUTPUT_TOKENS + 256
ARGUMENT_BYTES = 8192
MAX_FAILURES = 3


def request_budget(context_length: int) -> int:
    # Reserve one token per encoded byte, plus fixed response/framing room.
    # This is intentionally conservative and is independent of model telemetry.
    return min(REQUEST_BYTES, min(context_length, MAX_CONTEXT_TOKENS) - CONTEXT_RESERVE)
