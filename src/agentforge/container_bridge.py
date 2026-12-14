"""Container-side HTTP bridge. Its standard streams carry frames exclusively."""

import json
import struct
import sys
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import BinaryIO

HEADER = struct.Struct("!cII")
FRAME_LIMITS = {b"Q": 128 * 1024, b"H": 32, b"D": 8192, b"E": 160, b"Z": 0}
CHAT_PATH = "/v1/chat/completions"
EVENT_PREFIX = "AF05_BRIDGE "


class ProtocolError(ValueError):
    """The peer did not follow the bounded inference protocol."""


def _read(stream: BinaryIO, size: int, *, allow_eof: bool = False) -> bytes | None:
    data = bytearray()
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            if not data and allow_eof:
                return None
            raise ProtocolError("Truncated inference frame")
        data.extend(chunk)
    return bytes(data)


def receive(stream: BinaryIO) -> tuple[bytes, int, bytes] | None:
    header = _read(stream, HEADER.size, allow_eof=True)
    if header is None:
        return None
    kind, identifier, length = HEADER.unpack(header)
    if kind not in FRAME_LIMITS or not identifier or length > FRAME_LIMITS[kind]:
        raise ProtocolError("Invalid inference frame header")
    return kind, identifier, _read(stream, length)


def send(stream: BinaryIO, kind: bytes, identifier: int, payload: bytes = b"") -> None:
    if kind not in FRAME_LIMITS or not 1 <= identifier <= 0xffffffff or len(payload) > FRAME_LIMITS[kind]:
        raise ProtocolError("Invalid outbound inference frame")
    frame = HEADER.pack(kind, identifier, len(payload)) + payload
    if stream.write(frame) != len(frame):
        raise ProtocolError("Short inference frame write")
    stream.flush()


def bridge_event(event: str, **fields: int) -> None:
    print(EVENT_PREFIX + json.dumps({"event": event, **fields}, separators=(",", ":")), file=sys.stderr, flush=True)


def serve(port: int, reader: BinaryIO, writer: BinaryIO, *, emit: Callable[..., None] = bridge_event) -> None:
    sequence = 0
    events = 0

    def observe(event: str, **fields: int) -> None:
        nonlocal events
        if events < 64:
            events += 1
            emit(event, **fields)

    class Handler(BaseHTTPRequestHandler):
        timeout = 5
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def send_error(self, code, message=None, explain=None):
            # Keep request targets and headers out of stderr, even for malformed HTTP.
            if code == 501:
                observe("route_rejected", status=501)
            try:
                super().send_error(code)
            except (ConnectionError, TimeoutError):
                observe("client_disconnected")

        def do_POST(self):
            nonlocal sequence
            self.close_connection = True
            lengths = self.headers.get_all("Content-Length", ())
            if self.path != CHAT_PATH or self.headers.get("Transfer-Encoding") is not None:
                observe("route_rejected", status=403)
                self.send_error(403)
                return
            if len(lengths) != 1 or len(lengths[0]) > 6 or not lengths[0].isascii() or not lengths[0].isdigit():
                self.send_error(400)
                return
            length = int(lengths[0])
            if not 0 < length <= FRAME_LIMITS[b"Q"]:
                self.send_error(413)
                return
            try:
                body = _read(self.rfile, length)
            except (ProtocolError, ConnectionError, TimeoutError):
                observe("client_disconnected")
                return
            sequence += 1
            observe("request", sequence=sequence)
            try:
                send(writer, b"Q", sequence, body)
            except OSError:
                raise ProtocolError("Inference request pipe write failed") from None
            streaming = False
            connected = True

            def deliver(write: Callable[..., object], value: str | bytes) -> None:
                nonlocal connected
                if connected:
                    try:
                        write(value)
                    except (ConnectionError, TimeoutError):
                        connected = False
                        observe("client_disconnected", sequence=sequence)

            def headers(content_type: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()

            # Drain the response frames even if the HTTP client leaves. Only Z or E
            # lets the next request reuse the single-flight duplex stream safely.
            while True:
                try:
                    frame = receive(reader)
                except OSError:
                    raise ProtocolError("Inference response pipe read failed") from None
                if frame is None or frame[1] != sequence:
                    raise ProtocolError("Missing or mismatched inference response")
                kind, _, payload = frame
                if kind == b"E":
                    observe("relay_failed", sequence=sequence, status=502)
                    if not streaming and connected:
                        self.send_error(502)
                    return
                if not streaming and kind == b"H" and payload in (b"text/event-stream", b"application/json"):
                    deliver(headers, payload.decode("ascii"))
                    streaming = True
                elif streaming and kind == b"D" and payload:
                    deliver(self.wfile.write, f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n")
                elif streaming and kind == b"Z":
                    deliver(self.wfile.write, b"0\r\n\r\n")
                    event = "response_written" if connected else "response_incomplete"
                    observe(event, sequence=sequence)
                    return
                else:
                    raise ProtocolError("Invalid inference response sequence")

    class Server(HTTPServer):
        allow_reuse_address = False

        def handle_error(self, request, client_address):
            if isinstance(sys.exception(), (ConnectionError, TimeoutError)):
                observe("client_disconnected")
                return
            observe("bridge_failed")
            raise ProtocolError("Container inference protocol failed") from None

    with Server(("127.0.0.1", port), Handler) as server:
        print(server.server_port, file=sys.stderr, flush=True)
        server.serve_forever()


if __name__ == "__main__":
    try:
        serve(int(sys.argv[1]), sys.stdin.buffer, sys.stdout.buffer)
    except (OSError, ProtocolError):
        sys.exit(3)
