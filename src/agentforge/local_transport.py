"""Single-flight, bounded inference framing over a non-TTY duplex stream."""

import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Thread
from typing import BinaryIO

from .container_bridge import CHAT_PATH, ProtocolError, receive, send
from .gate_engine import ProcessResult
from .ollama_relay import RelayError, relay_chat

REQUEST_LIMIT = 12
TRANSFER_LIMIT = 8 * 1024 * 1024


@dataclass(frozen=True)
class AttachedResult(ProcessResult):
    duration_seconds: float = 0.0
    inference: dict = field(default_factory=dict)


def supervise(
    argv: tuple[str, ...], cwd: Path, endpoint: str, model: str, *,
    timeout: float, limit: int, cancel: Event, revalidate: Callable[[], None] | None = None,
    require_inference: bool = False,
    seed: bytes | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> ProcessResult:
    """Supervise a protocol frontend. The caller still owns container reconciliation."""
    if cancel.is_set():
        return ProcessResult("INTERRUPTED", process_state="NOT_STARTED")
    started = time.monotonic()
    deadline = started + timeout
    try:
        child = subprocess.Popen(
            argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={key: os.environ[key] for key in ("SystemRoot",) if key in os.environ},
        )
    except OSError:
        return AttachedResult("ERROR", detail="Transport frontend could not start", process_state="NOT_STARTED",
                              duration_seconds=time.monotonic() - started)

    stop = Event()
    protocol_failed = Event()
    overflow = Event()
    diagnostics = bytearray()
    journal = {"received": 0, "authorized": 0, "forwarded": 0, "completed": 0, "http_status": []}
    failures = []

    def observe(kind: str, value: int) -> None:
        if kind == "http_status":
            journal[kind].append(value)
        else:
            journal[kind] += value

    def exchange() -> None:
        try:
            if seed is not None:
                child.stdin.write(seed + b"\n")
                child.stdin.flush()
            count, _ = dispatch(child.stdout, child.stdin, endpoint, model, deadline=deadline, cancel=stop,
                                revalidate=revalidate, observe=observe)
            if require_inference and not count:
                failures.append("No inference requests received")
        except ProtocolError as exc:
            failures.append(str(exc))
            protocol_failed.set()
        except (OSError, ValueError) as exc:
            failures.append(f"Attached stream failed ({type(exc).__name__})")
            protocol_failed.set()

    def drain() -> None:
        try:
            while chunk := child.stderr.read1(8192):
                diagnostics.extend(chunk[:max(0, limit - len(diagnostics))])
                if len(diagnostics) >= limit:
                    overflow.set()
                    return
        except OSError as exc:
            failures.append(f"Diagnostic stream failed ({type(exc).__name__})")
            protocol_failed.set()

    workers = [Thread(target=target, daemon=True) for target in (exchange, drain)]
    for worker in workers:
        worker.start()
    status = "ERROR"
    detail = "Attached protocol failed"
    published = (0, 0)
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
            current = journal["received"], journal["completed"]
            if progress is not None and current != published:
                # The relay threads never call frontend code or wait for UI rendering.
                progress(*current)
                published = current
            if child.poll() is not None and not any(worker.is_alive() for worker in workers):
                if child.returncode:
                    status, detail = "EXITED", f"Attached frontend exited with status {child.returncode}"
                elif not failures:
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
    if failures and status in ("ERROR", "EXITED"):
        detail = "; ".join(failures)
        if child.poll():
            detail += f"; frontend exit {child.poll()}"
    return AttachedResult(
        status, child.poll(), stderr=bytes(diagnostics), detail=detail,
        process_state="COMPLETED" if settled else "UNCERTAIN",
        duration_seconds=round(time.monotonic() - started, 3),
        inference={**journal, "http_status": journal["http_status"].copy()},
    )


def dispatch(
    reader: BinaryIO, writer: BinaryIO, endpoint: str, model: str, *, deadline: float, cancel: Event,
    revalidate: Callable[[], None] | None = None,
    observe: Callable[[str, int], None] | None = None,
) -> tuple[int, int]:
    """Dispatch one attempt. The caller must supervise the pipes and close them on timeout."""
    identifier = total = 0
    while not cancel.is_set() and time.monotonic() < deadline:
        frame = receive(reader)
        if frame is None:
            return identifier, total
        kind, sequence, body = frame
        if observe:
            observe("received", 1)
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
                cancel=cancel, observe=observe, start=lambda kind, request_id=sequence: send(writer, b"H", request_id,
                                                                           kind.encode("ascii")), write=write,
            )
        except RelayError as exc:
            try:
                send(writer, b"E", sequence, b"Inference denied or upstream failed")
            except OSError:
                pass
            raise ProtocolError(f"Inference was not completed: {exc}") from exc
        else:
            send(writer, b"Z", sequence)
            if observe:
                observe("completed", 1)
    raise ProtocolError("Inference attempt cancelled or expired")
