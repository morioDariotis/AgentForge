"""Single-flight, bounded inference framing over a non-TTY duplex stream."""

import errno
import os
import subprocess
import time
import traceback
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Lock, Thread
from typing import BinaryIO

from .container_bridge import CHAT_PATH, ProtocolError, receive, send
from .diagnostics import compact_line, safe_text
from .gate_engine import ProcessResult, redact
from .ollama_relay import RelayError, relay_chat

REQUEST_LIMIT = 12
TRANSFER_LIMIT = 8 * 1024 * 1024
MAX_ISSUES = 12
PIPE_NAMES = ("stdin", "stdout", "stderr")
DIAGNOSTIC_WIRE_BYTES = 262_144


@dataclass(frozen=True)
class AttachedResult(ProcessResult):
    duration_seconds: float = 0.0
    inference: dict = field(default_factory=dict)
    failures: tuple[dict, ...] = ()
    pipe_cleanup: dict[str, str] = field(default_factory=dict)
    upstream_state: str = "UNKNOWN"
    upstream_finished: int = 0
    diagnostic_wire_bytes: int = 0
    diagnostic_omitted: int = 0

    @property
    def retryable_close(self) -> bool:
        """Only a documented pipe error after otherwise clean completion qualifies."""
        return (self.status == "ERROR" and self.exit_code == 0 and self.process_state == "COMPLETED"
                and self.upstream_state == "SETTLED" and self.inference.get("completed", 0) > 0
                and all(self.pipe_cleanup.get(name) in ("closed", "closed_with_error") for name in PIPE_NAMES)
                and bool(self.failures) and all(
                    issue["operation"] in {f"{name}.close" for name in PIPE_NAMES}
                    and (issue["errno"] in (errno.EINVAL, errno.EBADF, errno.EPIPE)
                         or issue["winerror"] in (6, 109, 232, 233)) for issue in self.failures
                ))


def describe_failure(operation: str, exc: Exception) -> dict:
    cause = exc
    for _ in range(5):
        if not isinstance(cause.__cause__, Exception):
            break
        cause = cause.__cause__
    number = getattr(cause, "errno", None)
    winerror = getattr(cause, "winerror", None)
    number = number if type(number) is int and 0 <= number <= 65_535 else None
    winerror = winerror if type(winerror) is int and 0 <= winerror <= 65_535 else None
    message = str(exc) if isinstance(exc, (ProtocolError, RelayError)) else (
        os.strerror(number) if number is not None else "Operation raised an exception"
    )
    frames = deque(traceback.walk_tb(cause.__traceback__), maxlen=5)
    message = redact(message) if len(message) <= 1024 and message.isprintable() else "Operation failed"
    return {"operation": operation, "exception": safe_text(type(cause).__name__, 64), "errno": number,
            "winerror": winerror, "message": message[:256],
            "traceback": [f"{Path(frame.f_code.co_filename).name}:{line} {frame.f_code.co_name}"[:112]
                          for frame, line in frames if Path(frame.f_code.co_filename).name in (
                              "local_transport.py", "container_bridge.py", "ollama_relay.py",
                              "subprocess.py", "threading.py", "client.py", "socket.py",
                          )]}


def supervise(
    argv: tuple[str, ...], cwd: Path, endpoint: str, model: str, *,
    timeout: float, limit: int, cancel: Event, revalidate: Callable[[], None] | None = None,
    require_inference: bool = False,
    seed: bytes | None = None,
    progress: Callable[[int, int], None] | None = None,
    compact_events: bool = False,
    inference=None,
) -> AttachedResult:
    """Supervise a protocol frontend. The caller still owns container reconciliation."""
    if cancel.is_set():
        return AttachedResult("INTERRUPTED", process_state="NOT_STARTED", upstream_state="SETTLED")
    started = time.monotonic()
    deadline = started + timeout
    try:
        child = subprocess.Popen(
            argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={key: os.environ[key] for key in ("SystemRoot",) if key in os.environ},
        )
    except (OSError, ValueError, RuntimeError) as exc:
        return AttachedResult("ERROR", detail="Transport frontend could not start", process_state="NOT_STARTED",
                              duration_seconds=round(time.monotonic() - started, 3), upstream_state="SETTLED",
                              failures=(describe_failure("frontend.start", exc),))

    stop = Event()
    protocol_failed = Event()
    overflow = Event()
    diagnostics = bytearray()
    journal = {"received": 0, "authorized": 0, "forwarded": 0, "completed": 0, "http_status": []}
    upstream_finished = 0
    diagnostic_wire_bytes = diagnostic_omitted = 0
    failures: list[dict] = []
    lock = Lock()

    def fail(operation: str, exc: Exception, *, fatal: bool = True) -> None:
        issue = describe_failure(operation, exc)
        with lock:
            if len(failures) < MAX_ISSUES:
                failures.append(issue)
        if fatal:
            protocol_failed.set()

    def observe(kind: str, value: int) -> None:
        nonlocal upstream_finished
        with lock:
            if kind == "http_status":
                journal[kind].append(value)
            elif kind == "upstream_finished":
                upstream_finished += value
            else:
                journal[kind] += value

    def exchange() -> None:
        operation = "stdin.seed_write"
        cleanup_errors = []

        def phase(name: str) -> None:
            nonlocal operation
            operation = name

        try:
            if seed is not None:
                if child.stdin.write(seed + b"\n") != len(seed) + 1:
                    raise ProtocolError("Short workspace seed write")
                phase("stdin.seed_flush")
                child.stdin.flush()
            count, _ = dispatch(child.stdout, child.stdin, endpoint, model, deadline=deadline, cancel=stop,
                                revalidate=revalidate, observe=observe, phase=phase,
                                cleanup_failure=lambda name, exc: cleanup_errors.append((name, exc)),
                                inference=inference)
            if require_inference and not count:
                raise ProtocolError("No inference requests received")
        except Exception as exc:  # noqa: BLE001 - a dead protocol worker must never look successful.
            fail(operation, exc)
        finally:
            for name, exc in cleanup_errors:
                fail(name, exc)

    def drain() -> None:
        nonlocal diagnostic_wire_bytes, diagnostic_omitted
        pending = b""
        oversized = False
        try:
            while chunk := child.stderr.read1(8192):
                with lock:
                    diagnostic_wire_bytes += len(chunk)
                    if diagnostic_wire_bytes > DIAGNOSTIC_WIRE_BYTES and compact_events:
                        overflow.set()
                        return
                    if compact_events:
                        *complete, pending = (pending + chunk).split(b"\n")
                        retained = []
                        for item in complete:
                            value = compact_line(item + b"\n") if not oversized and len(item) <= 11_000 else b""
                            diagnostic_omitted += not bool(value)
                            retained.append(value)
                            oversized = False
                        if len(pending) > 11_000:
                            pending = b""
                            oversized = True
                        chunk = b"".join(retained)
                    diagnostics.extend(chunk[:max(0, limit - len(diagnostics))])
                    if len(diagnostics) >= limit:
                        overflow.set()
                        return
        except Exception as exc:  # noqa: BLE001 - a dead diagnostic worker must never look successful.
            fail("stderr.read", exc)

    status = "ERROR"
    detail = "Attached protocol failed"
    published = (0, 0)
    workers = []
    pipes = {name: "unconfirmed" for name in PIPE_NAMES}
    terminated = None
    try:
        if any(getattr(child, name) is None for name in PIPE_NAMES):
            fail("pipes.initialize", RuntimeError())
        for name, target in (("exchange", exchange), ("stderr", drain)):
            if protocol_failed.is_set():
                break
            try:
                worker = Thread(target=target, daemon=True)
                workers.append((name, worker))
                worker.start()
            except (OSError, RuntimeError) as exc:
                fail(f"worker.{name}.start", exc)
                break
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
            with lock:
                current = journal["received"], journal["completed"]
            if progress is not None and current != published:
                # The relay threads never call frontend code or wait for UI rendering.
                try:
                    progress(*current)
                except Exception as exc:  # noqa: BLE001 - caller failures must be recorded before cleanup.
                    fail("progress.callback", exc)
                    break
                published = current
            try:
                terminated = child.poll()
            except OSError as exc:
                fail("frontend.poll", exc)
                break
            if terminated is not None and not any(worker.is_alive() for _, worker in workers):
                if not protocol_failed.is_set():
                    status, detail = "EXITED", "" if not terminated else f"Attached frontend exited with status {terminated}"
                break
            cancel.wait(0.02)
    finally:
        stop.set()
        if terminated is None:
            try:
                terminated = child.poll()
            except OSError as exc:
                fail("frontend.poll_cleanup", exc, fatal=False)
        if terminated is None:
            try:
                child.kill()
            except OSError as exc:
                fail("frontend.kill", exc, fatal=False)
            try:
                terminated = child.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired) as exc:
                fail("frontend.wait", exc, fatal=False)
                try:
                    terminated = child.poll()
                except OSError as poll_error:
                    fail("frontend.poll_after_wait", poll_error, fatal=False)
        for name, worker in workers:
            if worker.ident is not None:
                try:
                    worker.join(timeout=1)
                except (OSError, RuntimeError) as exc:
                    fail(f"worker.{name}.join", exc, fatal=False)
        workers_stopped = not any(worker.is_alive() for _, worker in workers)
        if terminated is not None and workers_stopped:
            for name in PIPE_NAMES:
                stream = getattr(child, name)
                if stream is None:
                    pipes[name] = "missing"
                    continue
                try:
                    stream.close()
                    pipes[name] = "closed"
                except (OSError, ValueError, RuntimeError) as exc:
                    pipes[name] = "error"
                    fail(f"{name}.close", exc, fatal=False)
                    try:
                        if stream.closed is True:
                            pipes[name] = "closed_with_error"
                    except (OSError, ValueError, RuntimeError) as state_error:
                        fail(f"{name}.closed", state_error, fatal=False)
    with lock:
        inference = {**journal, "http_status": journal["http_status"].copy()}
        upstream_state = "SETTLED" if workers_stopped and upstream_finished == journal["forwarded"] else "UNCERTAIN"
        captured = tuple(failures)
        captured_stderr = bytes(diagnostics)
        finished_count = upstream_finished
        wire_bytes, omitted = diagnostic_wire_bytes, diagnostic_omitted
    if captured and status in ("ERROR", "EXITED"):
        status = "ERROR"
        primary = captured[0]
        detail = f"{primary['message']} ({primary['operation']}; {primary['exception']})"
        if terminated:
            detail += f"; frontend exit {terminated}"
    return AttachedResult(
        status, terminated, stderr=captured_stderr, detail=detail,
        process_state="COMPLETED" if terminated is not None and upstream_state == "SETTLED" else "UNCERTAIN",
        duration_seconds=round(time.monotonic() - started, 3),
        inference=inference, failures=captured, pipe_cleanup=pipes, upstream_state=upstream_state,
        upstream_finished=finished_count, diagnostic_wire_bytes=wire_bytes, diagnostic_omitted=omitted,
    )


def dispatch(
    reader: BinaryIO, writer: BinaryIO, endpoint: str, model: str, *, deadline: float, cancel: Event,
    revalidate: Callable[[], None] | None = None,
    observe: Callable[[str, int], None] | None = None,
    phase: Callable[[str], None] = lambda _: None,
    cleanup_failure: Callable[[str, Exception], None] | None = None,
    inference=None,
) -> tuple[int, int]:
    """Dispatch one attempt. The caller must supervise the pipes and close them on timeout."""
    identifier = total = 0
    while not cancel.is_set() and time.monotonic() < deadline:
        phase("stdout.read_frame")
        frame = receive(reader)
        if frame is None:
            return identifier, total
        kind, sequence, body = frame
        if observe:
            observe("received", 1)
        if kind != b"Q" or sequence != identifier + 1 or sequence > REQUEST_LIMIT:
            raise ProtocolError("Invalid request order or attempt request limit exceeded")
        identifier = sequence
        upstream_recorded = False

        def track(kind, value):
            nonlocal upstream_recorded
            if kind == "upstream_finished":
                if upstream_recorded or value != 1:
                    raise ProtocolError("Duplicate upstream completion")
                upstream_recorded = True
            if observe:
                observe(kind, value)

        def reserve(size: int) -> None:
            nonlocal total
            total += size
            if total > TRANSFER_LIMIT or cancel.is_set() or time.monotonic() >= deadline:
                raise RelayError("Inference attempt transfer or time limit exceeded")

        def write(data: bytes, request_id: int = sequence) -> None:
            reserve(len(data))
            phase("stdin.write_response")
            send(writer, b"D", request_id, data)
            phase("upstream.exchange")

        def start(kind: str, request_id: int = sequence) -> None:
            phase("stdin.write_header")
            send(writer, b"H", request_id, kind.encode("ascii"))
            phase("upstream.exchange")

        try:
            reserve(len(body))
            phase("upstream.revalidate")
            if revalidate is not None:
                revalidate()
            phase("upstream.exchange")
            (inference or relay_chat)(
                endpoint, model, "POST", CHAT_PATH, body, timeout=min(300, deadline - time.monotonic()),
                cancel=cancel, observe=track if observe else None, start=start, write=write,
                cleanup_failure=cleanup_failure, phase=phase,
            )
        except RelayError as exc:
            try:
                send(writer, b"E", sequence, b"Inference denied or upstream failed")
            except (OSError, ValueError) as failure:
                if cleanup_failure is not None:
                    cleanup_failure("stdin.write_error", failure)
            raise ProtocolError(f"Inference was not completed: {exc}") from exc
        else:
            if observe and not upstream_recorded:
                track("upstream_finished", 1)
            phase("stdin.write_completion")
            send(writer, b"Z", sequence)
            if observe:
                observe("completed", 1)
    raise ProtocolError("Inference attempt cancelled or expired")
