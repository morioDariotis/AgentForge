"""Probe basic properties in the same restricted container configuration."""

import errno
import os
import socket
import sys
from pathlib import Path


def main() -> None:
    if os.getuid() != 65532 or any(Path(path).exists() for path in ("/var/run/docker.sock", "/workspace/.git")):
        raise ValueError("Unexpected identity or mount")
    volume = os.statvfs("/workspace")
    required = os.ST_NOEXEC | os.ST_NOSUID | os.ST_NODEV
    if not 0 < volume.f_blocks * volume.f_frsize <= 8 * 1024 * 1024 or volume.f_flag & required != required:
        raise ValueError("Workspace quota or mount flags are outside the approved profile")
    probe = Path("/workspace/.probe")
    with probe.open("xb") as stream:
        stream.write(b"probe")
    if probe.read_bytes() != b"probe":
        raise ValueError("Workspace write probe failed")
    probe.unlink()
    try:
        with Path("/opt/agentforge/.probe").open("xb"):
            pass
    except OSError as exc:
        if exc.errno not in (errno.EROFS, errno.EACCES):
            raise
    else:
        raise ValueError("Unexpected executable directory write")
    with socket.socket() as connection:
        connection.settimeout(1)
        if connection.connect_ex(("192.0.2.1", 443)) != errno.ENETUNREACH:
            raise ValueError("Network route reached beyond loopback")
    if list(Path("/workspace").iterdir()):
        raise ValueError("Workspace is not empty")
    if sys.argv[1:] == ["generic"]:
        for name in ("generic_workspace.py", "workspace_bundle.py"):
            helper = Path("/opt/agentforge") / name
            with helper.open("rb") as stream:
                if not stream.read(1):
                    raise ValueError("Generic workspace helper unavailable")
    print("WORKSPACE_PROBE_OK")


if __name__ == "__main__":
    main()
