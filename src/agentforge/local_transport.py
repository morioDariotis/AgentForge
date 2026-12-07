"""Single-flight, bounded inference framing over a non-TTY duplex stream."""

import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from threading import Event, Thread
from typing import BinaryIO

from .container_bridge import CHAT_PATH, ProtocolError, receive, send
from .gate_engine import ProcessResult
from .ollama_relay import RelayError, relay_chat

REQUEST_LIMIT = 12
TRANSFER_LIMIT = 8 * 1024 * 1024


def supervise(
    argv: tuple[str, ...], cwd: Path, endpoint: str, model: str, *,
    timeout: float, limit: int, cancel: Event, revalidate: Callable[[], None] | None = None,
    require_inference: bool = False,
) -> ProcessResult:
    """Supervise a protocol frontend. The caller still owns container reconciliation."""
    if cancel.is_set():
        return ProcessResult("INTERRUPTED", process_state="NOT_STARTED")
    deadline = time.monotonic() + timeout
    try:
        child = subprocess.Popen(
            argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={key: os.environ[key] for key in ("SystemRoot",) if key in os.environ},
        )
    except OSError:
        return ProcessResult("ERROR", detail="Transport frontend could not start", process_state="NOT_STARTED")

    stop = Event()
    protocol_failed = Event()
    overflow = Event()
    diagnostics = bytearray()

    def exchange() -> None:
        try:
            count, _ = dispatch(child.stdout, child.stdin, endpoint, model, deadline=deadline, cancel=stop,
                                revalidate=revalidate)
            if require_inference and not count:
                protocol_failed.set()
        except (OSError, ValueError):
            protocol_failed.set()

    def drain() -> None:
        try:
            while chunk := child.stderr.read1(8192):
                diagnostics.extend(chunk[:max(0, limit - len(diagnostics))])
                if len(diagnostics) >= limit:
                    overflow.set()
                    return
        except OSError:
            protocol_failed.set()

    workers = [Thread(target=target, daemon=True) for target in (exchange, drain)]
    for worker in workers:
        worker.start()
    status = "ERROR"
    detail = "Attached protocol failed"
    try:
        while True:
            if cancel.is_set():
                status, detail = "INTERRUPTED", "Attached protocol cancelled"
                break
            if time.monotonic() >= deadline:
                status, detail = "TIMEOUT", "Attached protocol deadline exceeded"
                break
            if overflow.is_set():
                status, detail = "LIMIT", "Attached diagnostics exceeded limit"
                break
            if protocol_failed.is_set():
                break
            if child.poll() is not None and not any(worker.is_alive() for worker in workers):
                status, detail = "EXITED", ""
                break
            cancel.wait(0.02)
    finally:
        stop.set()
        try:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass
        for worker in workers:
            worker.join(timeout=1)
        settled = child.poll() is not None and not any(worker.is_alive() for worker in workers)
        if settled:
            for stream in (child.stdin, child.stdout, child.stderr):
                stream.close()
    return ProcessResult(
        status, child.poll(), stderr=bytes(diagnostics), detail=detail,
        process_state="COMPLETED" if settled else "UNCERTAIN",
    )


def dispatch(
    reader: BinaryIO, writer: BinaryIO, endpoint: str, model: str, *, deadline: float, cancel: Event,
    revalidate: Callable[[], None] | None = None,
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
            if revalidate is not None:
                revalidate()
            relay_chat(
                endpoint, model, "POST", CHAT_PATH, body, timeout=min(300, deadline - time.monotonic()),
                cancel=cancel, start=lambda kind, request_id=sequence: send(writer, b"H", request_id,
                                                                           kind.encode("ascii")), write=write,
            )
        except RelayError:
            send(writer, b"E", sequence, b"Inference denied or upstream failed")
            raise ProtocolError("Inference was not completed")
        else:
            send(writer, b"Z", sequence)
    raise ProtocolError("Inference attempt cancelled or expired")
