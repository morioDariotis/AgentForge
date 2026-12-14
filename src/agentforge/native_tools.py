"""Deterministic file operations on the trusted, single-writer Docker projection."""

import json
import os
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

if __package__:
    from .workspace_bundle import (
        MAX_BUNDLE,
        MAX_FILE,
        MAX_FILES,
        SESSION_WRITE_MAX,
        encode,
        paths_checked,
    )
else:
    from workspace_bundle import (
        MAX_BUNDLE,
        MAX_FILE,
        MAX_FILES,
        SESSION_WRITE_MAX,
        encode,
        paths_checked,
    )

TOOL_BYTES = 3072
PROTECTED = frozenset(("verification", "af-package", "tests"))
EDIT_TOOLS = frozenset(("write_file", "replace_text"))


class ToolError(ValueError):
    """The message is a fixed machine-readable failure reason."""


def text_schema(maximum):
    return {"type": "string", "maxLength": maximum}


def schema(required, **properties):
    return {"type": "object", "required": list(required), "properties": properties, "additionalProperties": False}


PATH = text_schema(180)
CONTENT = text_schema(SESSION_WRITE_MAX)
LINE = {"type": "integer", "minimum": 1, "maximum": MAX_FILE}
SCHEMAS = {
    "list_files": schema(()),
    "read_file": schema(("path",), path=PATH, start_line=LINE, end_line=LINE),
    "search_text": schema(("text",), text=text_schema(128)),
    "write_file": schema(("path", "content"), path=PATH, content=CONTENT),
    "replace_text": schema(("path", "old", "new"), path=PATH, old=CONTENT, new=CONTENT),
    "finish": schema(()),
}
DESCRIPTIONS = {
    "list_files": "List approved paths and file sizes.",
    "read_file": "Read UTF-8 lines from one approved file. Lines start at one.",
    "search_text": "Find a literal single-line string in approved files.",
    "write_file": "Create or replace one writable file with complete UTF-8 content.",
    "replace_text": "Replace exactly one occurrence of an exact old fragment in a writable file.",
    "finish": "Finish editing so the independent verifier can run.",
}
TOOLS = [{"type": "function", "function": {"name": name, "description": DESCRIPTIONS[name], "parameters": shape}}
         for name, shape in SCHEMAS.items()]


def _unsafe(info):
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _json_size(value):
    return len(json.dumps(value, separators=(",", ":")).encode("ascii"))


def inventory(reads, writes, sizes=None):
    # Session preflight reserves the largest possible size field for future prerequisite files.
    return [{"path": name, "read": name in reads, "write": name in writes,
             "exists": sizes is None or name in sizes, "bytes": MAX_FILE if sizes is None else sizes.get(name)}
            for name in sorted(set(reads) | set(writes))]


class Workspace:
    def __init__(self, root: Path, reads, writes):
        self.root = root
        self.reads, self.writes = frozenset(reads), frozenset(writes)
        self.paths = tuple(sorted(self.reads | self.writes))
        paths_checked(self.paths)
        info = root.lstat()
        if (len(self.paths) > MAX_FILES or not stat.S_ISDIR(info.st_mode) or _unsafe(info)
                or any(name.split("/")[0].casefold() in PROTECTED for name in self.paths)):
            raise ToolError("unsafe_workspace")

    def _target(self, name):
        target = self.root
        parts = name.split("/")
        for component in parts[:-1]:
            target /= component
            info = target.lstat()
            if not stat.S_ISDIR(info.st_mode) or _unsafe(info):
                raise ToolError("unsafe_file")
        target /= parts[-1]
        try:
            info = target.lstat()
        except FileNotFoundError:
            return target, None
        if (not stat.S_ISREG(info.st_mode) or _unsafe(info) or info.st_nlink != 1 or info.st_size > MAX_FILE):
            raise ToolError("unsafe_file")
        return target, info

    def _bytes(self, name):
        target, info = self._target(name)
        if info is None:
            raise ToolError("missing_file")
        descriptor = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(descriptor, "rb") as stream:
            observed = os.fstat(stream.fileno())
            if (not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1
                    or (observed.st_dev, observed.st_ino) != (info.st_dev, info.st_ino)):
                raise ToolError("unsafe_file")
            value = stream.read(MAX_FILE + 1)
        if len(value) != info.st_size:
            raise ToolError("unsafe_file")
        return value

    @staticmethod
    def _write_bytes(content):
        try:
            value = content.encode("utf-8", "strict")
        except UnicodeError as exc:
            raise ToolError("invalid_text") from exc
        if len(value) > SESSION_WRITE_MAX:
            raise ToolError("file_limit")
        return value

    def _store(self, name, content):
        value = self._write_bytes(content)
        files = {name: value}
        total = len(value)
        for member in self.paths:
            if member != name and self._target(member)[1] is not None:
                files[member] = self._bytes(member)
                total += len(files[member])
                if total > MAX_BUNDLE:
                    raise ToolError("workspace_limit")
        try:
            encode(files)
        except ValueError as exc:
            raise ToolError("workspace_limit") from exc
        target, _ = self._target(name)
        with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(value)
                stream.close()
                temporary.chmod(0o644)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
        return {"bytes": len(value)}

    @staticmethod
    def _arguments(tool, args):
        if not isinstance(tool, str) or tool not in SCHEMAS:
            raise ToolError("unknown_tool")
        shape = SCHEMAS[tool]
        if (not isinstance(args, dict) or set(shape["required"]) - args.keys()
                or args.keys() - shape["properties"].keys()):
            raise ToolError("invalid_arguments")
        for name, value in args.items():
            limits = shape["properties"][name]
            if limits["type"] == "string":
                if not isinstance(value, str) or len(value) > limits["maxLength"]:
                    raise ToolError("invalid_arguments")
            elif type(value) is not int or not limits["minimum"] <= value <= limits["maximum"]:
                raise ToolError("invalid_arguments")

    def validate(self, tool, args):
        self._arguments(tool, args)
        if "path" in args:
            path = args["path"]
            allowed = self.reads if tool == "read_file" else self.writes
            if path not in allowed:
                raise ToolError("scope")
        if tool == "replace_text" and (path not in self.reads or not args["old"]):
            raise ToolError("scope" if path not in self.reads else "invalid_arguments")
        if tool == "write_file":
            self._write_bytes(args["content"])
        if tool == "read_file" and "end_line" in args and args["end_line"] < args.get("start_line", 1):
            raise ToolError("invalid_range")
        if tool == "search_text" and (not args["text"] or "\r" in args["text"] or "\n" in args["text"]):
            raise ToolError("invalid_arguments")

    def sizes(self):
        return {name: info.st_size for name in self.paths if (info := self._target(name)[1]) is not None}

    def validate_batch(self, calls):
        edited = set()
        sizes = None
        for _, tool, args in calls:
            self.validate(tool, args)
            if tool not in EDIT_TOOLS:
                continue
            path = args["path"]
            if path in edited:
                raise ToolError("conflicting_edits")
            edited.add(path)
            if sizes is None:
                sizes = self.sizes()
            try:
                content = args["content"] if tool == "write_file" else self._replacement(**args)
            except ToolError as exc:
                if str(exc) in ("missing_file", "missing_match", "ambiguous_match"):
                    continue  # These are runtime outcomes, with the remaining batch explicitly skipped.
                raise
            except UnicodeError as exc:
                raise ToolError("invalid_text") from exc
            sizes[path] = len(self._write_bytes(content))
            # Match the exact compact JSON/base64 workspace bundle encoding, without copying files.
            if 1 + sum(len(name) + 8 + 4 * ((size + 2) // 3) for name, size in sizes.items()) > MAX_BUNDLE:
                raise ToolError("workspace_limit")

    def invoke(self, tool, args):
        self.validate(tool, args)
        try:
            return getattr(self, "_" + tool)(**args)
        except FileNotFoundError as exc:
            raise ToolError("missing_file") from exc
        except UnicodeError as exc:
            raise ToolError("invalid_text") from exc
        except OSError as exc:
            raise ToolError("filesystem_error") from exc

    def _list_files(self):
        rows = []
        for name in self.paths:
            _, info = self._target(name)
            rows.append({"path": name, "bytes": info.st_size if info else None, "writable": name in self.writes})
        result = {"files": rows, "omitted": 0}
        while _json_size(result) > TOOL_BYTES:
            rows.pop()
            result["omitted"] += 1
        return result

    def _read_file(self, path, start_line=1, end_line=None):
        rows = self._bytes(path).decode("utf-8").splitlines(keepends=True)
        end = min(len(rows), start_line + 63, end_line or len(rows))
        result = {"text": "", "start_line": start_line, "next_line": None}
        for index in range(start_line - 1, end):
            previous = result["text"]
            result["text"] += rows[index]
            result["next_line"] = index + 2 if index + 1 < len(rows) else None
            if _json_size(result) > TOOL_BYTES:
                if index + 1 == start_line:
                    raise ToolError("response_limit")
                result.update(text=previous, next_line=index + 1)
                break
        return result

    def _search_text(self, text):
        matches = []
        for name in sorted(self.reads):
            if self._target(name)[1] is None:
                continue
            for number, line in enumerate(self._bytes(name).decode("utf-8").splitlines(), 1):
                if text in line:
                    row = {"path": name, "line": number}
                    if len(matches) == 24 or _json_size({"matches": [*matches, row], "truncated": True}) > TOOL_BYTES:
                        return {"matches": matches, "truncated": True}
                    matches.append(row)
        return {"matches": matches, "truncated": False}

    def _write_file(self, path, content):
        return self._store(path, content)

    def _replacement(self, path, old, new):
        content = self._bytes(path).decode("utf-8")
        index = content.find(old)
        if index < 0:
            raise ToolError("missing_match")
        if content.find(old, index + 1) >= 0:
            raise ToolError("ambiguous_match")
        return content[:index] + new + content[index + len(old):]

    def _replace_text(self, path, old, new):
        return self._store(path, self._replacement(path, old, new))

    @staticmethod
    def _finish():
        return {"finished": True}
