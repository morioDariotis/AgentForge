"""Local Git worktree inspection and portable integration setup."""

import json
import os
import shutil
import stat
import subprocess
import tomllib
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from uuid import uuid4

from .plan import load_plan


class RepositoryError(ValueError):
    pass


class UnsafePath(RepositoryError):
    pass


@dataclass
class RepositoryInspection:
    selected_path: str
    git_root: str | None = None
    valid: bool = False
    head: str | None = None
    branch: str | None = None
    head_state: str | None = None
    dirty: bool | None = None
    integration: str = "unknown"
    access: dict[str, bool] = field(default_factory=dict)
    unsafe: bool = False
    error: str | None = None


def _entry(path: Path, *, directory: bool | None, missing: bool = False) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing:
            return None
        raise
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise UnsafePath(f"Symbolic link or reparse point: {path}")
    is_directory = stat.S_ISDIR(info.st_mode)
    if not (is_directory or stat.S_ISREG(info.st_mode)) or (
        directory is not None and directory != is_directory
    ):
        raise UnsafePath(f"Unexpected filesystem entry: {path}")
    return info


def _directory(path: Path) -> Path:
    path = path.absolute()
    if ".." in path.parts or (os.name == "nt" and path.drive.startswith("\\\\")):
        raise UnsafePath(f"Ambiguous directory: {path}")
    for parent in (*reversed(path.parents), path):
        if os.name == "nt" and parent.name and (
            parent.is_reserved() or ":" in parent.name or parent.name.endswith((" ", "."))
        ):
            raise UnsafePath(f"Ambiguous Windows path: {parent}")
        _entry(parent, directory=True)
    return path.resolve(strict=True)


def _check_git_metadata(metadata: Path) -> None:
    """Check the local metadata tree without traversing linked entries."""
    excluded = {"commondir", "gitdir", "objects/info/alternates", "objects/info/http-alternates"}
    pending = [metadata]
    while pending:
        folder = pending.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                path = Path(entry.path)
                relative = path.relative_to(metadata).as_posix()
                if (relative.casefold() if os.name == "nt" else relative) in excluded:
                    raise UnsafePath(f"External or linked Git metadata: {path}")
                # Git expects these paths to have a specific type when present.
                directory = None
                if relative in {"objects", "objects/info", "objects/pack", "refs", "reftable"}:
                    directory = True
                elif relative in {"HEAD", "config", "config.worktree", "index", "packed-refs"}:
                    directory = False
                info = _entry(path, directory=directory)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)


def _git(root: Path, *args: str, allowed=(0,), input_data=None, isolated=False) -> subprocess.CompletedProcess:
    from .session_budget import bounded_timeout

    executable = "git.exe" if os.name == "nt" else "git"
    git = next(
        (candidate for entry in os.get_exec_path() if Path(entry).is_absolute()
         if (candidate := shutil.which(str(Path(entry) / executable)))),
        None,
    )
    if git is None:
        raise RepositoryError("Git executable is unavailable on PATH")
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
    )
    options = ["-c", "core.fsmonitor=false"]
    if isolated:
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1")
        options.extend(("--no-replace-objects", "-c", f"core.attributesFile={os.devnull}",
                        "-c", f"core.excludesFile={os.devnull}"))
    try:
        result = subprocess.run(
            [git, *options, "-C", str(root), *args],
            env=env, input=input_data, capture_output=True, timeout=bounded_timeout(15), check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RepositoryError(f"Git {args[0]} timed out") from exc
    if result.returncode not in allowed:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise RepositoryError(f"Git {args[0]} exited {result.returncode}: {detail or 'no diagnostic'}")
    return result


def _integration(root: Path) -> str:
    folder = root / ".agentforge"
    if _entry(folder, directory=True, missing=True) is None:
        return "absent"
    config = folder / "project.toml"
    if _entry(config, directory=False, missing=True) is None:
        return "incomplete"
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
        if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
            return "invalid"
        project_id = data.get("project_id")
        if not isinstance(project_id, str) or not project_id.strip():
            return "invalid"
        plan = Path(data["plan"])
        if (plan.anchor or not plan.parts or ".." in plan.parts
                or plan.parts[0].casefold() == ".git"
                or any(":" in part for part in plan.parts)):
            raise UnsafePath("Configured plan must be a relative path inside the worktree")
        target = root / plan
        try:
            _directory(target.parent)
        except FileNotFoundError:
            return "incomplete"
        if os.name == "nt" and (target.is_reserved() or target.name.endswith((" ", "."))):
            raise UnsafePath(f"Ambiguous Windows plan path: {target}")
        if _entry(target, directory=False, missing=True) is None:
            return "incomplete"
        load_plan(target)
    except UnsafePath:
        raise
    except (ValueError, KeyError, TypeError):
        return "invalid"
    return "valid"


def inspect_repository(path: Path, *, isolated=False) -> RepositoryInspection:
    report = RepositoryInspection(str(path.absolute()))
    git = partial(_git, isolated=isolated)
    try:
        root = _directory(path)
        report.selected_path = str(root)
        report.access = {
            "root_read": os.access(root, os.R_OK),
            "root_write": os.access(root, os.W_OK),
            "root_search": os.access(root, os.X_OK),
        }
        if not (report.access["root_read"] and report.access["root_search"]):
            raise RepositoryError("Repository read or search access check failed")
        # Reject gitfiles and linked metadata before running Git in the selection.
        for parent in (root, *root.parents):
            metadata = parent / ".git"
            if _entry(metadata, directory=True, missing=True) is not None:
                if parent != root:
                    report.git_root = str(parent)
                    raise UnsafePath("Select the Git worktree root explicitly")
                _check_git_metadata(metadata)
                break
        else:
            raise RepositoryError("No Git worktree found at the selected directory")

        git_root = git(root, "rev-parse", "--show-toplevel").stdout.decode("utf-8").rstrip("\r\n")
        report.git_root = str(_directory(Path(git_root)))
        if Path(report.git_root) != root or not root.samefile(report.git_root):
            raise UnsafePath("Select the Git worktree root explicitly")
        _entry(root / ".git", directory=True)
        report.valid = True
        branch = git(root, "symbolic-ref", "--quiet", "HEAD", allowed=(0, 1))
        if branch.returncode == 0:
            ref = branch.stdout.decode("utf-8").rstrip("\r\n")
            if not ref.startswith("refs/heads/"):
                raise UnsafePath("HEAD points outside refs/heads")
            report.branch = ref.removeprefix("refs/heads/")
        head = git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", allowed=(0, 1))
        if head.returncode == 0:
            report.head = head.stdout.decode("ascii").strip()
            report.head_state = "attached" if report.branch else "detached"
        elif report.branch and git(root, "show-ref", "--exists", ref, allowed=(0, 2)).returncode == 2:
            report.head_state = "unborn"
        else:
            raise RepositoryError("HEAD does not resolve to a commit")

        # Status may invoke clean filters or inspect nested submodule repositories.
        index = git(root, "ls-files", "--stage", "-z").stdout
        if any(entry.startswith(b"160000 ") for entry in index.split(b"\0")):
            raise UnsafePath("Git submodules prevent safe status inspection")
        flags = git(root, "ls-files", "-v", "-z").stdout
        # -v lowercases assume-unchanged tags. S marks skip-worktree.
        if any(tag[:1] == b"S" or tag[:1].islower() for tag in flags.split(b"\0")):
            raise UnsafePath("Git assume-unchanged or skip-worktree flags prevent safe status inspection")
        tracked = git(root, "ls-files", "-z").stdout
        if tracked:
            attributes = git(root, "check-attr", "-z", "--stdin", "filter", input_data=tracked).stdout
            if any(value not in (b"unspecified", b"unset") for value in attributes.split(b"\0")[2::3]):
                raise UnsafePath("Tracked paths with Git filter attributes prevent safe status inspection")
        status = git(root, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=all")
        report.dirty = bool(status.stdout)
        report.integration = _integration(root)
    except UnsafePath as exc:
        report.unsafe = True
        report.error = str(exc)
    except (RepositoryError, OSError, UnicodeError) as exc:
        report.error = str(exc)
    return report


def initialize_repository(path: Path, *, confirmed: bool = False) -> str:
    if not confirmed:
        raise RepositoryError("Repository initialization requires explicit --confirm")
    report = inspect_repository(path)
    if report.error or not report.valid:
        raise RepositoryError(report.error or "Invalid Git worktree")
    if report.dirty is not False:
        raise RepositoryError("Repository working tree is dirty")
    if report.integration == "valid":
        return "already_initialized"
    if report.integration != "absent":
        raise RepositoryError(f"Existing integration is {report.integration}; review it before retrying")
    if not all(report.access.values()):
        raise RepositoryError("Repository access check failed")

    root = _directory(path)
    if root != Path(report.git_root):
        raise UnsafePath("Repository root changed during inspection")
    folder = root / ".agentforge"
    config = (
        f'schema_version = 1\nproject_id = "{uuid4()}"\n'
        'plan = ".agentforge/plan.json"\n'
    )
    # Schema v1 requires a nonempty milestone and task list.
    plan = {
        "schema_version": 1,
        "revision": 1,
        "milestones": [{"id": "START", "title": "Project setup"}],
        "tasks": [{
            "id": "START.01", "milestone": "START", "title": "Define project scope",
            "objective": "Document the intended project scope and acceptance criteria",
            "spec": ".agentforge/plan.json", "depends_on": [],
            "scope": [".agentforge/plan.json"], "acceptance": ["Project scope reviewed by a human"],
        }],
    }
    folder.mkdir()
    created = folder.lstat()
    for name, content in (("plan.json", json.dumps(plan, indent=2) + "\n"), ("project.toml", config)):
        _directory(folder)
        if not os.path.samestat(created, folder.lstat()):
            raise UnsafePath("Integration directory changed during initialization")
        with (folder / name).open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
    return "initialized"
