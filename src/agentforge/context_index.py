"""Pinned Codebase Memory CLI lookup inside the existing offline Docker boundary."""

import hashlib
import json
import re
import shutil
from datetime import datetime
from time import monotonic
from uuid import uuid4

from .docker_backend import DockerBackend
from .gate_engine import redact
from .gate_spec import GateError, TrustedModel, fingerprint
from .local_approval import Digest, GitSha
from .repository import _directory, _entry

VERSION = "0.13.0"
BINARY_BYTES = 351650656
BINARY_SHA = "5de0b8c9dcf511fe1960c5f42f1b06f3bb9426a3a1beb5e7b3c7bb12567b090e"
ARCHIVE_SHA = "1d5faa15a19db9237fc5ccba5820f9c8c097b9e5001e28e99df7af98614c7681"

_CLI = """\
import hashlib, json, os, subprocess, sys
from pathlib import Path
manifest, query, digest = json.loads(sys.argv[1])
tool = Path("/workspace/codebase-memory-mcp")
with tool.open("rb") as stream:
    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
        raise SystemExit("Index executable digest mismatch")
source = Path("/workspace/source")
if {p.relative_to(source).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in source.rglob("*") if p.is_file()} != manifest:
    raise SystemExit("Index source projection mismatch")
os.environ.clear()
os.environ.update(HOME="/tmp", PATH="/usr/bin:/bin", CBM_CACHE_DIR="/tmp/cache",
                  CBM_RUNTIME_DIR="/tmp/runtime", CBM_ALLOWED_ROOT=str(source),
                  CBM_WORKERS="2", CBM_LOG_LEVEL="error")
os.mkdir("/tmp/runtime", 0o700)
def call(*args):
    p = subprocess.run([str(tool), *args], capture_output=True, timeout=30, check=True)
    if len(p.stdout) > 32768:
        raise SystemExit("Indexer result exceeds bound")
    return p.stdout
if call("--version").strip() != b"codebase-memory-mcp 0.13.0":
    raise SystemExit("Unexpected indexer version")
index = json.loads(call("cli", "index_repository", "--repo-path", str(source)))
if index.get("status") != "indexed" or index.get("project") != "workspace-source":
    raise SystemExit("Index did not bind the exact projection")
search = json.loads(call("cli", "search_graph", "--project", "workspace-source",
                         "--query", query, "--include-connected", "true", "--limit", "20",
                         "--max-output-tokens", "1600", "--format", "json"))
print(json.dumps({"index": {key: index[key] for key in ("files_indexed", "nodes", "edges")}, "search": search},
                 separators=(",", ":"), ensure_ascii=True))
"""


class ContextIndexApproval(TrustedModel):
    source: str
    baseline: GitSha
    files: dict[str, Digest]
    query: str
    image: str
    settings: Digest
    binary: Digest = BINARY_SHA
    expires: datetime


def binary_path(base):
    return base.parent / "tools" / f"cbm-v{VERSION}" / "codebase-memory-mcp"


def check_binary(path):
    if not path.is_file():
        raise GateError("Optional Codebase Memory indexer is absent. Built-in context suggestions remain available.")
    _directory(path.parent)
    info = _entry(path, directory=False)
    if info.st_nlink != 1 or info.st_size != BINARY_BYTES:
        raise GateError("Optional indexer does not match the reviewed release size.")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != BINARY_SHA:
            raise GateError("Optional indexer does not match the reviewed release digest.")
    return path


def objective_query(objective):
    query = " ".join(dict.fromkeys(re.findall(r"[A-Za-z0-9_]{3,}", objective)))[:160]
    if not query:
        raise GateError("Describe an objective with searchable terms.")
    return query


def parse_search(raw, allowed):
    value = json.loads(raw)
    search = value["search"]
    if search["cols"] != ["qn", "label", "file", "lines", "rank"] or not isinstance(search["rows"], list):
        raise GateError("Indexer returned an unsupported search result.")
    rows = []
    for row in search["rows"][:20]:
        if (isinstance(row, list) and len(row) == 5 and isinstance(row[2], str) and row[2] in allowed
                and all(isinstance(item, str) and len(item) <= 240 and redact(item) == item
                        and all(char.isprintable() for char in item) for item in row[:4])):
            rows.append(tuple(row[:4]))
    index = value["index"]
    if any(type(index.get(name)) is not int or index[name] < 0 for name in ("files_indexed", "nodes", "edges")):
        raise GateError("Indexer returned invalid graph metrics.")
    return rows, index


def run_index(backend_executable, state, binary, approval, files, cancel):
    root = _directory(state) / f"context-{uuid4().hex}"
    root.mkdir(mode=0o700)
    projection = root / "projection"
    projection.mkdir()
    copied = projection / "codebase-memory-mcp"
    shutil.copyfile(binary, copied)
    copied.chmod(0o755)
    check_binary(copied)
    source = projection / "source"
    source.mkdir()
    for name, data in files.items():
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(data)
    backend = DockerBackend(backend_executable, root)
    run = uuid4().hex
    parameters = json.dumps([approval.files, approval.query, approval.binary], separators=(",", ":"))
    began = monotonic()
    result = backend.run_verifier(run, approval.image, ("/usr/local/bin/python", "-IB", "-c", _CLI, parameters),
                                  projection, 100, 16_384, cancel)
    if result.process_state != "COMPLETED":
        raise GateError(f"Indexer termination requires ownership inspection: {root.name}/{run}.")
    # The isolated mount is read-only. Verify the copied tool, then remove only owned inputs.
    check_binary(copied)
    copied.unlink()
    from .isolated_verifier import DockerVerifier
    DockerVerifier._verify_and_remove_inputs(source, files)
    projection.rmdir()
    if result.status != "EXITED" or result.exit_code != 0:
        raise GateError("Optional isolated indexer failed; use the built-in context suggestions.")
    rows, metrics = parse_search(result.stdout, files)
    evidence = {"rows": rows, "metrics": metrics, "seconds": round(monotonic() - began, 3),
                "output_bytes": len(result.stdout), "baseline": approval.baseline, "approval": fingerprint(approval),
                "projection": approval.files, "image": approval.image, "binary": approval.binary}
    DockerBackend._store(root / "context.json", evidence)
    return evidence
