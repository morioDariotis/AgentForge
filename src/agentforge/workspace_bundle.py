"""Bounded file bundles for the Docker handoff. No archive extraction APIs."""

import base64
import json
import re
import stat
from pathlib import Path, PureWindowsPath

MAX_BUNDLE = 524_288
MAX_FILES = 128
MAX_FILE = 131_072
SESSION_WRITE_MAX = 32_768


def paths_checked(paths) -> None:
    seen = {}
    files = set()
    for path in paths:
        if not isinstance(path, str) or not 1 <= len(path) <= 180:
            raise ValueError("Invalid bundle path length or type")
        parts = path.split("/")
        if any(not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", part)
               or part.endswith(".") or PureWindowsPath(part).is_reserved() for part in parts):
            raise ValueError("Unsafe bundle path")
        if path in files:
            raise ValueError("Duplicate bundle path")
        files.add(path)
        for end in range(1, len(parts) + 1):
            prefix = "/".join(parts[:end])
            if seen.setdefault(prefix.casefold(), prefix) != prefix:
                raise ValueError("Case-colliding bundle paths")
    if any(any(part in files for part in ("/".join(path.split("/")[:end])
                                         for end in range(1, len(path.split("/"))))) for path in files):
        raise ValueError("Bundle file/directory collision")


def _unique(items):
    value = {}
    for key, entry in items:
        if key in value:
            raise ValueError("Duplicate bundle key")
        value[key] = entry
    return value


def encode(files: dict[str, bytes]) -> bytes:
    paths_checked(files)
    if len(files) > MAX_FILES or any(len(content) > MAX_FILE for content in files.values()):
        raise ValueError("Bundle file count or size limit exceeded")
    result = json.dumps([
        [path, base64.b64encode(content).decode("ascii")] for path, content in sorted(files.items())
    ], separators=(",", ":")).encode("ascii")
    if len(result) > MAX_BUNDLE:
        raise ValueError("Workspace bundle exceeds the byte bound")
    return result


def decode(raw: bytes) -> dict[str, bytes]:
    if len(raw) > MAX_BUNDLE:
        raise ValueError("Workspace bundle exceeds the byte bound")
    try:
        entries = json.loads(raw, object_pairs_hook=_unique)
    except (UnicodeError, RecursionError) as exc:
        raise ValueError("Invalid workspace bundle") from exc
    if not isinstance(entries, list) or len(entries) > MAX_FILES or any(
        not isinstance(item, list) or len(item) != 2 or not all(isinstance(value, str) for value in item)
        for item in entries
    ):
        raise ValueError("Malformed workspace bundle")
    paths_checked(item[0] for item in entries)
    files = {path: base64.b64decode(content, validate=True) for path, content in entries}
    if any(len(content) > MAX_FILE for content in files.values()):
        raise ValueError("Workspace member exceeds the byte bound")
    return files


def export_tree(root: Path) -> bytes:
    files = {}
    pending = [root]
    visited = 0
    size = 0
    while pending:
        directory = pending.pop()
        for item in directory.iterdir():
            visited += 1
            if visited > MAX_FILES * 2:
                raise ValueError("Workspace entry count exceeded")
            name = item.relative_to(root).as_posix()
            paths_checked((name,))
            info = item.lstat()
            if stat.S_ISDIR(info.st_mode):
                pending.append(item)
                continue
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o644 or info.st_size > MAX_FILE):
                raise ValueError("Unsafe workspace member")
            with item.open("rb") as stream:
                content = stream.read(MAX_FILE + 1)
            if len(content) != info.st_size:
                raise ValueError("Workspace member size changed")
            size += len(content)
            if size > MAX_BUNDLE:
                raise ValueError("Workspace content exceeds the byte bound")
            files[name] = content
    return encode(files)
