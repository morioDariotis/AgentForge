"""Trusted Git worktree ownership, scope checks and checkpoint creation."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from .gate_engine import Observation
from .gate_spec import GateError, TrustedModel, path_matches, relative_path
from .repository import _check_git_metadata, _directory, _entry, inspect_repository
from .runtime import Candidate, Commit, Review

_COMMIT = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
_BRANCH = re.compile(r"af-candidate/[a-z0-9][a-z0-9-]{0,62}\Z")
_PROTECTED = (".agentforge", ".github", "tests", "gates", "AGENTS.md", ".gitignore", "pyproject.toml", "uv.lock")


@dataclass(frozen=True)
class Change:
    status: str
    path: str
    previous: str | None = None

    def paths(self) -> tuple[str, ...]:
        return (self.path,) if self.previous is None else (self.previous, self.path)


@dataclass(frozen=True)
class OwnedWorktree:
    repository: str
    root: str
    branch: str
    baseline: str


@dataclass(frozen=True)
class Composition:
    digest: str
    changes: tuple[Change, ...]
    cumulative: tuple[Change, ...]


class ProtectedApproval(TrustedModel):
    tree: Commit
    paths: tuple[str, ...]
    decision: Review


def _safe_paths(paths: list[str] | tuple[str, ...]) -> None:
    seen = {}
    for path in paths:
        relative_path(path)
        if unicodedata.normalize("NFC", path) != path:
            raise GateError(f"Noncanonical Unicode path: {path!r}")
        parts = path.split("/")
        for end in range(1, len(parts) + 1):
            prefix = "/".join(parts[:end])
            previous = seen.setdefault(prefix.casefold(), prefix)
            if previous != prefix:
                raise GateError(f"Ambiguous case variants: {previous!r} and {prefix!r}")


class Worktrees:
    """Manage a dedicated directory writable only by the trusted orchestrator."""

    def __init__(self, directory: Path, *, prepare: bool = True):
        self.directory = _directory(directory)
        self.hooks = self.directory / "disabled-hooks"
        if prepare:
            self.hooks.mkdir(exist_ok=True)
            _directory(self.hooks)
        elif _entry(self.hooks, directory=True, missing=True) is not None:
            _directory(self.hooks)
        executable = shutil.which("git")
        if executable is None:
            raise GateError("Git is unavailable")
        self.git = str(Path(executable).resolve(strict=True))

    def _git(self, root: Path, *args: str, accepted=(0,), input_data=None) -> subprocess.CompletedProcess:
        from .session_budget import bounded_timeout

        _directory(self.hooks)
        if any(self.hooks.iterdir()):
            raise GateError("Git hook directory is not empty")
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(
            GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
            GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
        )
        try:
            result = subprocess.run(
                [self.git, "--no-pager", "--no-replace-objects", "-c", f"core.hooksPath={self.hooks}",
                 "-c", "core.fsmonitor=false", "-c", f"core.attributesFile={os.devnull}",
                 "-c", f"core.excludesFile={os.devnull}",
                 "-c", "core.longpaths=true", "-c", "commit.gpgsign=false",
                 "-c", "user.name=AgentForge Orchestrator", "-c", "user.email=agentforge@localhost",
                 "-C", str(root), *args],
                capture_output=True, check=False, env=env, input=input_data, timeout=bounded_timeout(30),
            )
        except subprocess.TimeoutExpired as exc:
            raise GateError(f"Git {args[0]} timed out") from exc
        if result.returncode not in accepted:
            detail = (result.stderr or result.stdout).decode("utf-8", "replace").strip()[:1024]
            raise GateError(f"Git {args[0]} exited {result.returncode}: {detail}")
        return result

    def _commit(self, root: Path, sha: str) -> str:
        if not _COMMIT.fullmatch(sha):
            raise GateError("An exact commit SHA is required")
        actual = self._git(root, "rev-parse", "--verify", sha + "^{commit}").stdout.decode("ascii").strip()
        if actual != sha:
            raise GateError("Requested snapshot is not the exact commit")
        return actual

    def _tree_entries(self, root: Path, sha: str) -> dict[str, tuple[bytes, bytes]]:
        result = self._git(root, "ls-tree", "-r", "-z", sha).stdout
        entries = {}
        for entry in result.split(b"\0"):
            if not entry:
                continue
            metadata, name = entry.split(b"\t", 1)
            mode, kind, oid = metadata.split()
            if mode not in (b"100644", b"100755") or kind != b"blob":
                raise GateError("Commit includes a symbolic link or unsupported Git entry")
            entries[name.decode("utf-8")] = (mode, oid)
        _safe_paths(list(entries))
        return entries

    def _tree_paths(self, root: Path, sha: str) -> list[str]:
        return list(self._tree_entries(root, sha))

    def _check_filters(self, root: Path, paths: list[str], source: str | None = None) -> None:
        if not paths:
            return
        args = ("--source=" + source,) if source else ()
        data = "\0".join(paths).encode("utf-8") + b"\0"
        attrs = self._git(root, "check-attr", *args, "-z", "--stdin", "filter", input_data=data).stdout
        if any(value not in (b"unspecified", b"unset") for value in attrs.split(b"\0")[2::3]):
            raise GateError("Git filter attributes are unsupported in candidate worktrees")

    def create(
        self, repository: Path, baseline: str, *, branch: str | None = None, start: str | None = None,
    ) -> OwnedWorktree:
        self.hooks.mkdir(exist_ok=True)
        _directory(self.hooks)
        report = inspect_repository(repository, isolated=True)
        if report.error or not report.valid:
            raise GateError(report.error or "Invalid source repository")
        source = _directory(repository)
        self._commit(source, baseline)
        start = baseline if start is None else self._commit(source, start)
        self._require_ancestor(source, baseline, start)
        paths = self._tree_paths(source, start)
        self._check_filters(source, paths, start)
        identifier = uuid4().hex
        branch = branch if branch is not None else f"af-candidate/{identifier}"
        if not _BRANCH.fullmatch(branch):
            raise GateError("Invalid owned candidate branch")
        root = self.directory / f"wt-{identifier[:16]}"
        if root.exists() or self._record(root).exists():
            raise GateError("Candidate worktree path already exists")
        if self.directory.is_relative_to(source) or source.is_relative_to(self.directory):
            raise GateError("Worktree registry must be separate from the source repository")
        self._git(source, "worktree", "add", "-b", branch, str(root), start)
        owned = OwnedWorktree(str(source), str(root), branch, baseline)
        with self._record(root).open("x", encoding="utf-8") as stream:
            json.dump(asdict(owned), stream, sort_keys=True)
        self._identity(owned)
        return owned

    def _record(self, root: Path) -> Path:
        if root.parent != self.directory or not re.fullmatch(r"wt-[a-f0-9]{16}", root.name):
            raise GateError("Worktree is outside the owned registry")
        return self.directory / (root.name + ".json")

    @staticmethod
    def _pointer(path: Path) -> str:
        _entry(path, directory=False)
        if path.stat().st_size > 8192:
            raise GateError("Git metadata pointer is too large")
        return path.read_text(encoding="utf-8").rstrip("\r\n")

    def _identity(self, owned: OwnedWorktree) -> Path:
        root = _directory(Path(owned.root))
        record = self._record(root)
        if json.loads(self._pointer(record)) != asdict(owned):
            raise GateError("Worktree ownership record differs")
        source = _directory(Path(owned.repository))
        common = _directory(source / ".git")
        _check_git_metadata(common)
        metadata = _directory(common / "worktrees" / root.name)
        pointer = self._pointer(root / ".git")
        if (not pointer.startswith("gitdir: ") or Path(pointer[8:]) != metadata
                or Path(self._pointer(metadata / "gitdir")) != root / ".git"
                or self._pointer(metadata / "commondir") != "../.."):
            raise GateError("Worktree Git metadata relationship differs")
        actual = self._git(root, "rev-parse", "--show-toplevel").stdout.decode("utf-8").strip()
        branch = self._git(root, "symbolic-ref", "--short", "HEAD").stdout.decode("utf-8").strip()
        if Path(actual) != root or branch != owned.branch:
            raise GateError("Worktree identity or branch changed")
        self._commit(source, owned.baseline)
        return root

    def _files(self, root: Path) -> list[str]:
        paths = []
        pending = [root]
        while pending:
            folder = pending.pop()
            with os.scandir(folder) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    if path == root / ".git":
                        continue
                    relative = relative_path(path.relative_to(root).as_posix())
                    paths.append(relative)
                    info = _entry(path, directory=None)
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(path)
                    elif info.st_nlink != 1:
                        raise GateError(f"Candidate has a hard-linked file: {relative}")
        _safe_paths(paths)
        return paths

    def inspect(self, owned: OwnedWorktree) -> tuple[Change, ...]:
        root = self._identity(owned)
        paths = self._files(root)
        flags = self._git(root, "ls-files", "-v", "-z").stdout.split(b"\0")
        if any(entry[:1] == b"S" or entry[:1].islower() for entry in flags):
            raise GateError("Candidate uses hidden index flags")
        tracked = self._git(root, "ls-files", "--stage", "-z").stdout.split(b"\0")
        if any(entry and entry.split(b" ", 1)[0] not in (b"100644", b"100755") for entry in tracked):
            raise GateError("Candidate index contains unsupported Git entries")
        paths.extend(entry[2:].decode("utf-8") for entry in flags if entry)
        _safe_paths(paths)
        self._check_filters(root, paths)
        raw = self._git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored").stdout
        entries = iter(raw.decode("utf-8").rstrip("\0").split("\0")) if raw else iter(())
        changes = []
        for entry in entries:
            status, path = entry[:2], entry[3:]
            previous = next(entries) if "R" in status or "C" in status else None
            changes.append(Change(status, path.rstrip("/") if status == "!!" else path, previous))
        _safe_paths([path for change in changes for path in change.paths()])
        return tuple(changes)

    def _committed(self, root: Path, baseline: str, candidate: str) -> tuple[Change, ...]:
        raw = self._git(root, "diff", "--no-ext-diff", "--no-textconv", "--name-status", "-z",
                        "--find-renames", baseline, candidate, "--").stdout
        entries = iter(raw.decode("utf-8").rstrip("\0").split("\0")) if raw else iter(())
        changes = []
        for status in entries:
            path = next(entries)
            if status.startswith(("R", "C")):
                changes.append(Change(status, next(entries), path))
            else:
                changes.append(Change(status, path))
        return tuple(changes)

    def _is_ancestor(self, root: Path, older: str, newer: str) -> bool:
        return self._git(root, "merge-base", "--is-ancestor", older, newer, accepted=(0, 1)).returncode == 0

    def _require_ancestor(self, root: Path, older: str, newer: str) -> None:
        if not self._is_ancestor(root, older, newer):
            raise GateError(f"Candidate history is missing required ancestor {older}")

    def composition(
        self, owned: OwnedWorktree, candidate: Candidate, prerequisites: tuple[str, ...], *, milestone: bool = False,
    ) -> Composition:
        return self._composition(self._identity(owned), owned, candidate, prerequisites, milestone)

    def _composition(
        self, root: Path, owned: OwnedWorktree, candidate: Candidate,
        prerequisites: tuple[str, ...], milestone: bool,
    ) -> Composition:
        if candidate.baseline_sha != owned.baseline:
            raise GateError("Candidate baseline is not the owned worktree baseline")
        sha = self._commit(root, candidate.sha)
        self._require_ancestor(root, owned.baseline, sha)
        commits = sorted(set(prerequisites))
        for commit in commits:
            self._commit(root, commit)
            self._require_ancestor(root, owned.baseline, commit)
            self._require_ancestor(root, commit, sha)
        cumulative = self._committed(root, owned.baseline, sha)
        frontier = []
        changes = cumulative
        if commits and not milestone:
            frontier = [commit for commit in commits if not any(
                commit != other and self._is_ancestor(root, commit, other) for other in commits
            )]
            baseline = self._tree_entries(root, owned.baseline)
            inherited = {}
            for commit in frontier:
                snapshot = self._tree_entries(root, commit)
                for path in baseline.keys() | snapshot.keys():
                    value = snapshot.get(path)
                    if value != baseline.get(path):
                        if path in inherited and inherited[path] != value:
                            raise GateError(f"Divergent prerequisites changed the same path: {path}")
                        inherited[path] = value
            expected = baseline | inherited
            actual = self._tree_entries(root, sha)
            changes = tuple(
                Change("M", path) for path in sorted(expected.keys() | actual.keys())
                if expected.get(path) != actual.get(path)
            )
        material = json.dumps({
            "candidate": sha, "baseline": owned.baseline, "prerequisites": commits,
            "frontier": frontier, "milestone": milestone, "changes": [asdict(item) for item in changes],
        }, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return Composition(hashlib.sha256(material).hexdigest(), changes, cumulative)

    def _blob_rules(self, root: Path, paths: list[str]) -> dict[str, dict[str, str]]:
        if not paths:
            return {}
        names = ("text", "eol", "filter", "ident", "working-tree-encoding", "crlf")
        data = "\0".join(paths).encode("utf-8") + b"\0"
        result = self._git(root, "check-attr", "-z", "--stdin", *names, input_data=data).stdout
        fields = result.decode("utf-8").split("\0")
        rules = {path: {} for path in paths}
        for path, name, value in zip(fields[0:-1:3], fields[1::3], fields[2::3], strict=True):
            rules[path][name] = value
        for path, attrs in rules.items():
            if any(attrs[name] not in ("unspecified", "unset") for name in names[2:]):
                raise GateError(f"Unsupported Git content transformation: {path}")
            if attrs["text"] not in ("unspecified", "unset", "set", "auto"):
                raise GateError(f"Unsupported Git text attribute: {path}")
            if attrs["eol"] not in ("unspecified", "lf", "crlf"):
                raise GateError(f"Unsupported Git eol attribute: {path}")
            if attrs["text"] == "unset" and attrs["eol"] != "unspecified":
                raise GateError(f"Conflicting Git text and eol attributes: {path}")
        return rules

    def _config(self, root: Path, key: str, default: str) -> str:
        value = self._git(root, "config", "--get", key, accepted=(0, 1))
        return value.stdout.decode("utf-8").strip().lower() if value.returncode == 0 else default

    def _verify_content(self, root: Path, entries: dict[str, tuple[bytes, bytes]]) -> None:
        raw = self._git(root, "ls-files", "--stage", "-z").stdout
        index = {}
        for entry in raw.split(b"\0"):
            if entry:
                metadata, path = entry.split(b"\t", 1)
                mode, oid, stage = metadata.split()
                if stage != b"0":
                    raise GateError("Candidate index contains unmerged entries")
                index[path.decode("utf-8")] = (mode, oid)
        if index != entries:
            raise GateError("Candidate index differs from the committed tree")
        rules = self._blob_rules(root, list(entries))
        algorithm = self._git(root, "rev-parse", "--show-object-format").stdout.decode("ascii").strip()
        if algorithm not in ("sha1", "sha256"):
            raise GateError("Unsupported Git object format")
        autocrlf = self._config(root, "core.autocrlf", "false")
        eol = self._config(root, "core.eol", "native")
        if autocrlf not in ("true", "false", "input") or eol not in ("lf", "crlf", "native"):
            raise GateError("Unsupported Git line-ending configuration")
        for name, (mode, oid) in entries.items():
            path = root / name
            _directory(path.parent)
            info = _entry(path, directory=False)
            if info.st_nlink != 1:
                raise GateError(f"Candidate has a hard-linked file: {name}")
            if os.name != "nt" and bool(info.st_mode & stat.S_IXUSR) != (mode == b"100755"):
                raise GateError(f"Candidate executable mode differs from the committed tree: {name}")
            with path.open("rb") as stream:
                digest = hashlib.new(algorithm, f"blob {os.fstat(stream.fileno()).st_size}\0".encode("ascii"))
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest().encode("ascii") == oid:
                continue
            attrs = rules[name]
            converts = attrs["text"] in ("set", "auto") or autocrlf == "true"
            native_crlf = autocrlf == "true" or (
                autocrlf == "false" and (eol == "crlf" or (eol == "native" and os.name == "nt"))
            )
            crlf = attrs["eol"] == "crlf" or (
                attrs["eol"] == "unspecified" and attrs["text"] != "unset" and converts and native_crlf
            )
            if crlf:
                with path.open("rb") as stream:
                    contents = stream.read(16_777_217)
                flattened = contents.replace(b"\r\n", b"")
                if len(contents) <= 16_777_216 and b"\r" not in flattened and b"\n" not in flattened:
                    actual = self._git(root, "hash-object", f"--path={name}", "--stdin", input_data=contents).stdout.strip()
                    if actual == oid:
                        continue
            raise GateError(f"Candidate file content differs from the committed blob: {name}")

    @staticmethod
    def _scope(
        changes: tuple[Change, ...], scope: tuple[str, ...] | None, protected: tuple[str, ...],
        approval: ProtectedApproval | None = None,
    ) -> None:
        _safe_paths((*(scope or ()), *protected, *(approval.paths if approval else ())))
        for change in changes:
            if change.status == "!!":
                raise GateError("Candidate contains ignored content")
            for path in change.paths():
                relative_path(path)
                if Path(path).name.casefold() == ".gitattributes":
                    raise GateError(f"Protected candidate path: {path}")
                if any(
                    path_matches(path.casefold(), prefix.casefold()) for prefix in (*_PROTECTED, *protected)
                ) and (approval is None or path not in approval.paths):
                    raise GateError(f"Protected candidate path: {path}")
                if scope is not None and not any(path_matches(path, allowed) for allowed in scope):
                    raise GateError(f"Candidate path is outside approved scope: {path}")

    def checkpoint(
        self, owned: OwnedWorktree, scope: tuple[str, ...], message: str, *, protected: tuple[str, ...] = (),
        approval: ProtectedApproval | None = None, prerequisites: tuple[str, ...] = (),
    ) -> str:
        root = self._identity(owned)
        self._scope(self.inspect(owned), scope, protected, approval)
        current = self._git(root, "rev-parse", "HEAD").stdout.decode("ascii").strip()
        parent = self._composition(root, owned, Candidate(
            sha=current, baseline_sha=owned.baseline, plan_revision=1,
        ), prerequisites, False)
        self._scope(parent.cumulative, None, protected, approval)
        self._scope(parent.changes, scope, protected, approval)
        self._git(root, "add", "-A", "--", ".")
        self._scope(self.inspect(owned), scope, protected, approval)
        tree = self._git(root, "write-tree").stdout.decode("ascii").strip()
        if approval is not None and tree != approval.tree:
            raise GateError("Staged tree does not match the independently approved protected changes")
        parent_tree = self._git(root, "rev-parse", current + "^{tree}").stdout.decode("ascii").strip()
        if tree == parent_tree:
            raise GateError("No candidate changes to checkpoint")
        self._tree_paths(root, tree)
        self._scope(self._committed(root, current, tree), scope, protected, approval)
        sha = self._git(root, "commit-tree", tree, "-p", current, "-m", message).stdout.decode("ascii").strip()
        self._git(root, "update-ref", "refs/heads/" + owned.branch, sha, current)
        self.observe(owned, Candidate(sha=sha, baseline_sha=owned.baseline, plan_revision=1), scope,
                     protected=protected, approval=approval, prerequisites=prerequisites)
        return sha

    def observe(
        self, owned: OwnedWorktree, candidate: Candidate, scope: tuple[str, ...], *, protected: tuple[str, ...] = (),
        approval: ProtectedApproval | None = None, prerequisites: tuple[str, ...] = (), milestone: bool = False,
    ) -> Observation:
        root = self._identity(owned)
        composition = self._composition(root, owned, candidate, prerequisites, milestone)
        sha = candidate.sha
        if self._git(root, "rev-parse", "HEAD").stdout.decode("ascii").strip() != sha or self.inspect(owned):
            raise GateError("Worktree is not clean at the exact candidate")
        self._verify_content(root, self._tree_entries(root, sha))
        self._scope(composition.cumulative, None, protected, approval)
        self._scope(composition.changes, scope, protected, approval)
        if approval is not None:
            tree = self._git(root, "rev-parse", sha + "^{tree}").stdout.decode("ascii").strip()
            if tree != approval.tree:
                raise GateError("Candidate tree does not match the independently approved protected changes")
        return Observation(
            root, candidate, tuple(sorted({path for item in composition.changes for path in item.paths()})),
            composition.digest,
        )

    def verifier_input(self, owned: OwnedWorktree, candidate: Candidate, inputs: tuple[str, ...],
                       trusted_tests: tuple[str, ...]) -> dict[str, bytes]:
        """Read a bounded projection of exact Git blobs, independent of checkout conversion."""
        from .workspace_bundle import MAX_BUNDLE, MAX_FILE, paths_checked

        paths_checked(inputs)
        root = self._identity(owned)
        entries = self._tree_entries(root, self._commit(root, candidate.sha))
        baseline = self._tree_entries(root, self._commit(root, candidate.baseline_sha)) if trusted_tests else {}
        if any(name not in entries or entries[name] != baseline.get(name) for name in trusted_tests):
            raise GateError("Trusted test differs from the accepted baseline")
        result = {}
        total = 0
        for name in inputs:
            if name not in entries:
                raise GateError("Approved verifier input is missing from the exact candidate")
            mode, object_id = entries[name]
            if mode != b"100644":
                raise GateError("Verifier projection requires a non-executable Git blob")
            blob = object_id.decode("ascii")
            size = int(self._git(root, "cat-file", "-s", blob).stdout)
            total += size
            if size > MAX_FILE or total > MAX_BUNDLE:
                raise GateError("Verifier input exceeds its byte bound")
            data = self._git(root, "cat-file", "blob", blob).stdout
            if len(data) != size:
                raise GateError("Verifier blob size changed")
            result[name] = data
        return result

    def cleanup(self, owned: OwnedWorktree, *, confirmed: bool = False) -> None:
        if not confirmed:
            raise GateError("Cleaning up a worktree requires confirmation")
        root = self._identity(owned)
        if self.inspect(owned):
            raise GateError("Refusing to remove a changed worktree")
        self._git(Path(owned.repository), "worktree", "remove", str(root))
        self._record(root).unlink()
