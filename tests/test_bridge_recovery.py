import http.client
import socket
import struct
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module

import pytest

bridge = import_module("agentforge.container_bridge")


@pytest.mark.parametrize("streaming", [False, True])
def test_bridge_drains_disconnected_client_and_accepts_next_request(streaming):
    args = (sys.executable, bridge.__file__, "0")
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        with ThreadPoolExecutor() as threads:
            try:
                port = int(threads.submit(child.stderr.readline).result(timeout=5))
                head = b"POST /v1/chat/completions HTTP/1.1\r\nHost: localhost\r\nContent-Length: "
                with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
                    if streaming:
                        client.sendall(head + b"2\r\n\r\n{}")
                        assert threads.submit(bridge.receive, child.stdout).result(timeout=5) == (b"Q", 1, b"{}")
                        bridge.send(child.stdin, b"H", 1, b"text/event-stream")
                        assert b"200" in client.recv(4096)
                        linger = "HH" if sys.platform == "win32" else "ii"
                        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack(linger, 1, 0))
                    else:
                        client.sendall(head + b"100\r\n\r\nx")
                        client.shutdown(socket.SHUT_WR)
                if streaming:
                    for _ in range(8):
                        bridge.send(child.stdin, b"D", 1, b"x" * 8192)
                    bridge.send(child.stdin, b"Z", 1)

                def normal_client():
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        connection.request("POST", "/not-an-approved-route", b"{}")
                        with connection.getresponse() as rejected:
                            assert rejected.status == 403
                        connection.request("POST", bridge.CHAT_PATH, b"{}")
                        with connection.getresponse() as response:
                            return response.read()
                    finally:
                        connection.close()

                response = threads.submit(normal_client)
                sequence = 2 if streaming else 1
                assert threads.submit(bridge.receive, child.stdout).result(timeout=5) == (b"Q", sequence, b"{}")
                for kind, body in ((b"H", b"application/json"), (b"D", b"{}"), (b"Z", b"")):
                    bridge.send(child.stdin, kind, sequence, body)
                assert response.result(timeout=5) == b"{}" and child.poll() is None
            finally:
                child.terminate()
                child.wait(timeout=5)
        logs = child.stderr.read()
    assert b'"event":"client_disconnected"' in logs and b'"event":"response_written"' in logs
    assert b'"event":"route_rejected"' in logs and b"not-an-approved-route" not in logs
    assert (b'"event":"response_incomplete"' in logs) == streaming
