"""Single-flight, bounded inference framing over a non-TTY duplex stream."""

import time
from threading import Event
from typing import BinaryIO

from .container_bridge import CHAT_PATH, ProtocolError, receive, send
from .ollama_relay import RelayError, relay_chat

REQUEST_LIMIT = 12
TRANSFER_LIMIT = 8 * 1024 * 1024


def dispatch(
    reader: BinaryIO, writer: BinaryIO, endpoint: str, model: str, *, deadline: float, cancel: Event,
) -> tuple[int, int]:
    """Dispatch one attempt. The caller must supervise the pipes and close them on timeout."""
    identifier = total = 0
    while not cancel.is_set() and time.monotonic() < deadline:
        frame = receive(reader)
        if frame is None:
            return identifier, total
        kind, sequence, body = frame
        if kind != b"Q" or sequence != identifier + 1 or sequence > REQUEST_LIMIT:
            raise ProtocolError("Invalid request order or attempt request limit exceeded")
        identifier = sequence

        def reserve(size: int) -> None:
            nonlocal total
            total += size
            if total > TRANSFER_LIMIT or cancel.is_set() or time.monotonic() >= deadline:
                raise RelayError("Inference attempt transfer or time limit exceeded")

        def write(data: bytes, request_id: int = sequence) -> None:
            reserve(len(data))
            send(writer, b"D", request_id, data)

        try:
            reserve(len(body))
            relay_chat(
                endpoint, model, "POST", CHAT_PATH, body, timeout=min(300, deadline - time.monotonic()),
                cancel=cancel, start=lambda kind, request_id=sequence: send(writer, b"H", request_id,
                                                                           kind.encode("ascii")), write=write,
            )
        except RelayError:
            send(writer, b"E", sequence, b"Inference denied or upstream failed")
        else:
            send(writer, b"Z", sequence)
    raise ProtocolError("Inference attempt cancelled or expired")
