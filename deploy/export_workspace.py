"""Export an exact stopped fixture from a read-only workspace mount."""

import io
import os
import stat
import sys
import tarfile
from pathlib import Path


def export(workspace: Path) -> bytes:
    if sorted(path.name for path in workspace.iterdir()) != ["result.txt"]:
        raise ValueError("Unexpected workspace entries")
    file = workspace / "result.txt"
    mode = file.lstat().st_mode
    if not stat.S_ISREG(mode) or mode & 0o7111:
        raise ValueError("The workspace result must be a non-executable regular file")
    descriptor = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024:
            raise ValueError("Unsafe workspace result")
        payload = stream.read(1025)
        if len(payload) != info.st_size:
            raise ValueError("Workspace result changed or exceeded its limit")
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w", format=tarfile.USTAR_FORMAT) as package:
        entry = tarfile.TarInfo("result.txt")
        entry.size = len(payload)
        entry.mode = 0o644
        package.addfile(entry, io.BytesIO(payload))
    return archive.getvalue()


if __name__ == "__main__":
    try:
        sys.stdout.buffer.write(export(Path("/workspace")))
    except (OSError, ValueError):
        sys.exit("Workspace export refused")
