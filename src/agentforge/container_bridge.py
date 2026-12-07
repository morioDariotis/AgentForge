"""Container-side HTTP bridge. Its standard streams carry frames exclusively."""

import struct
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import BinaryIO

HEADER = struct.Struct("!cII")
FRAME_LIMITS = {b"Q": 128 * 1024, b"H": 32, b"D": 8192, b"E": 160, b"Z": 0}
CHAT_PATH = "/v1/chat/completions"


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


def serve(port: int, reader: BinaryIO, writer: BinaryIO) -> None:
    sequence = 0

    class Handler(BaseHTTPRequestHandler):
        timeout = 5
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_POST(self):
            nonlocal sequence
            self.close_connection = True
            lengths = self.headers.get_all("Content-Length", ())
            if self.path != CHAT_PATH or self.headers.get("Transfer-Encoding") is not None:
                self.send_error(403)
                return
            if len(lengths) != 1 or len(lengths[0]) > 6 or not lengths[0].isascii() or not lengths[0].isdigit():
                self.send_error(400)
                return
            length = int(lengths[0])
            if not 0 < length <= FRAME_LIMITS[b"Q"]:
                self.send_error(413)
                return
            body = _read(self.rfile, length)
            sequence += 1
            send(writer, b"Q", sequence, body)
            streaming = False
            while True:
                frame = receive(reader)
                if frame is None or frame[1] != sequence:
                    raise ProtocolError("Missing or mismatched inference response")
                kind, _, payload = frame
                if kind == b"E":
                    if not streaming:
                        self.send_error(502, "Local inference refused")
                    return
                if not streaming and kind == b"H" and payload in (b"text/event-stream", b"application/json"):
                    self.send_response(200)
                    self.send_header("Content-Type", payload.decode("ascii"))
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    streaming = True
                elif streaming and kind == b"D" and payload:
                    self.wfile.write(f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n")
                elif streaming and kind == b"Z":
                    self.wfile.write(b"0\r\n\r\n")
                    return
                else:
                    raise ProtocolError("Invalid inference response sequence")

    class Server(HTTPServer):
        allow_reuse_address = False

        def handle_error(self, request, client_address):
            raise ProtocolError("Container inference connection failed")

    with Server(("127.0.0.1", port), Handler) as server:
        print(server.server_port, file=sys.stderr, flush=True)
        server.serve_forever()


if __name__ == "__main__":
    serve(int(sys.argv[1]), sys.stdin.buffer, sys.stdout.buffer)
