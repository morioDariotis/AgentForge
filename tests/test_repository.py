import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentforge import repository
from agentforge.cli import main
from agentforge.repository import (
    RepositoryError,
    initialize_repository,
    inspect_repository,
)


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def worktree(tmp_path):
    root = tmp_path / "work tree"
    root.mkdir()
    git(root, "init", "-b", "fixture")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", "Fixture")
    return root


def test_inspect_clean_worktree_is_read_only(worktree):
    before = {path.relative_to(worktree): path.stat().st_mtime_ns
              for path in worktree.rglob("*")}
    result = inspect_repository(worktree)
    assert result.valid and not result.error and not result.dirty
    assert result.selected_path == result.git_root == str(worktree.resolve())
    assert (result.head_state, result.branch, result.head) == (
        "attached", "fixture", git(worktree, "rev-parse", "HEAD"),
    )
    assert result.integration == "absent"
    assert all(result.access.values())
    assert before == {path.relative_to(worktree): path.stat().st_mtime_ns
                      for path in worktree.rglob("*")}


def test_non_repo_and_missing_path(tmp_path):
    for path in (tmp_path, tmp_path / "missing"):
        result = inspect_repository(path)
        assert not result.valid and result.error
        with pytest.raises(RepositoryError):
            initialize_repository(path, confirmed=True)
        assert not (path / ".agentforge").exists()


def test_subdirectory_requires_explicit_root(worktree):
    child = worktree / "child"
    child.mkdir()
    result = inspect_repository(child)
    assert result.unsafe and not result.valid
    assert result.git_root == str(worktree.resolve())
    with pytest.raises(RepositoryError, match="root explicitly"):
        initialize_repository(child, confirmed=True)


def test_unborn_and_detached(worktree, tmp_path):
    git(tmp_path, "init", "-b", "unborn")
    unborn = inspect_repository(tmp_path)
    assert (unborn.head_state, unborn.branch, unborn.head) == ("unborn", "unborn", None)
    git(worktree, "checkout", "--detach")
    detached = inspect_repository(worktree)
    assert detached.head_state == "detached" and detached.branch is None and detached.head


def test_dirty_and_unconfirmed_refuse_writes(worktree):
    with pytest.raises(RepositoryError, match="--confirm"):
        initialize_repository(worktree)
    (worktree / "untracked").write_text("dirty", encoding="utf-8")
    assert inspect_repository(worktree).dirty is True
    with pytest.raises(RepositoryError, match="dirty"):
        initialize_repository(worktree, confirmed=True)
    assert not (worktree / ".agentforge").exists()


@pytest.mark.parametrize("flag", ["assume-unchanged", "skip-worktree"])
def test_hidden_worktree_change_is_refused(worktree, flag):
    tracked = worktree / "tracked.txt"
    tracked.write_text("original\n", encoding="utf-8")
    git(worktree, "add", "tracked.txt")
    git(worktree, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-m", "Tracked fixture")
    git(worktree, "update-index", f"--{flag}", "--", "tracked.txt")
    tracked.write_text("modified\n", encoding="utf-8")
    assert git(worktree, "status", "--porcelain") == ""
    index = worktree / ".git" / "index"
    original = index.read_bytes()

    result = inspect_repository(worktree)
    assert result.valid and result.unsafe and result.dirty is None
    with pytest.raises(RepositoryError, match=flag):
        initialize_repository(worktree, confirmed=True)
    assert index.read_bytes() == original
    assert not (worktree / ".agentforge").exists()


def test_denied_access(worktree, monkeypatch):
    access = os.access
    monkeypatch.setattr(os, "access", lambda path, mode: mode != os.W_OK and access(path, mode))
    assert inspect_repository(worktree).access["root_write"] is False
    with pytest.raises(RepositoryError, match="access check"):
        initialize_repository(worktree, confirmed=True)
    assert not (worktree / ".agentforge").exists()


def test_denied_directory_creation(worktree, monkeypatch):
    mkdir = Path.mkdir

    def deny(path, *args, **kwargs):
        if path == worktree / ".agentforge":
            raise PermissionError("fixture denies creation")
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", deny)
    with pytest.raises(PermissionError, match="denies creation"):
        initialize_repository(worktree, confirmed=True)


def test_interrupted_initialization_remains_incomplete(worktree, monkeypatch):
    open_path = Path.open

    def interrupt(path, mode="r", *args, **kwargs):
        if path.name == "project.toml" and mode == "x":
            raise PermissionError("fixture denies config creation")
        return open_path(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", interrupt)
    with pytest.raises(PermissionError, match="denies config creation"):
        initialize_repository(worktree, confirmed=True)
    result = inspect_repository(worktree)
    assert result.integration == "incomplete" and result.dirty
    plan = worktree / ".agentforge" / "plan.json"
    original = plan.read_bytes()
    with pytest.raises(RepositoryError, match="dirty"):
        initialize_repository(worktree, confirmed=True)
    assert plan.read_bytes() == original


def test_gitfile_is_refused(tmp_path):
    (tmp_path / ".git").write_text("gitdir: ../outside\n", encoding="utf-8")
    result = inspect_repository(tmp_path)
    assert result.unsafe and not result.valid
    assert not (tmp_path / ".agentforge").exists()


@pytest.mark.parametrize("relative", ["config", "index", "objects", "objects/pack"])
def test_linked_git_metadata_is_refused_before_git(worktree, tmp_path, monkeypatch, relative):
    metadata = worktree / ".git" / relative
    directory = relative.startswith("objects")
    if relative == "index" and not metadata.exists():
        git(worktree, "read-tree", "HEAD")
    outside = tmp_path / "external"
    metadata.rename(outside)
    real_link = True
    if os.name == "nt" and directory:
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(metadata), str(outside)],
            check=True, capture_output=True,
        )
    else:
        try:
            metadata.symlink_to(outside, target_is_directory=directory)
        except OSError as exc:
            if os.name != "nt" or exc.winerror != 1314:
                raise
            # Restricted Windows identities can create junctions but not file links.
            outside.rename(metadata)
            real_link = False
            lstat = Path.lstat

            def reparse_file(path):
                result = lstat(path)
                if path == metadata:
                    return SimpleNamespace(
                        st_mode=result.st_mode,
                        st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                    )
                return result

            monkeypatch.setattr(Path, "lstat", reparse_file)

    def unexpected_git(*args, **kwargs):
        pytest.fail("Git was invoked before rejecting linked metadata")

    monkeypatch.setattr(repository, "_git", unexpected_git)
    try:
        result = inspect_repository(worktree)
        assert result.unsafe and not result.valid and result.dirty is None
        with pytest.raises(RepositoryError, match="link or reparse"):
            initialize_repository(worktree, confirmed=True)
        assert not (worktree / ".agentforge").exists()
    finally:
        if real_link:
            if os.name == "nt" and directory:
                metadata.rmdir()
            else:
                metadata.unlink()


def test_linked_selection_and_integration(worktree, tmp_path):
    if os.name == "nt":
        def link(path, target):
            subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(path), str(target)],
                check=True, capture_output=True,
            )
    else:
        def link(path, target):
            path.symlink_to(target, target_is_directory=True)

    alias = tmp_path / "alias"
    outside = tmp_path / "outside"
    outside.mkdir()
    link(alias, worktree)
    link(worktree / ".agentforge", outside)
    try:
        for path in (alias, worktree):
            assert inspect_repository(path).unsafe
            with pytest.raises(RepositoryError, match="link or reparse"):
                initialize_repository(path, confirmed=True)
        assert list(outside.iterdir()) == []
    finally:
        for path in (alias, worktree / ".agentforge"):
            path.rmdir() if os.name == "nt" else path.unlink()


@pytest.mark.parametrize("plan", ["../outside.json", "/outside.json", "C:outside.json"])
def test_escaping_plan_is_unsafe(worktree, plan):
    folder = worktree / ".agentforge"
    folder.mkdir()
    config = folder / "project.toml"
    config.write_text(
        f'schema_version = 1\nproject_id = "fixture"\nplan = "{plan}"\n', encoding="utf-8",
    )
    assert inspect_repository(worktree).unsafe
    with pytest.raises(RepositoryError, match="relative path"):
        initialize_repository(worktree, confirmed=True)


@pytest.mark.parametrize("config", [None, "invalid TOML"])
def test_existing_partial_or_invalid_integration_is_preserved(worktree, config):
    folder = worktree / ".agentforge"
    folder.mkdir()
    if config is not None:
        (folder / "project.toml").write_text(config, encoding="utf-8")
        git(worktree, "add", ".agentforge/project.toml")
        git(worktree, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-m", "Existing configuration")
    state = "incomplete" if config is None else "invalid"
    assert inspect_repository(worktree).integration == state
    with pytest.raises(RepositoryError, match=state):
        initialize_repository(worktree, confirmed=True)
    assert not (folder / "plan.json").exists()
    if config is not None:
        assert (folder / "project.toml").read_text(encoding="utf-8") == config


def test_git_errors_and_environment_override(worktree, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_DIR", str(worktree / ".git"))
    assert not inspect_repository(tmp_path).valid
    monkeypatch.delenv("GIT_DIR")
    (worktree / "data").write_text("data", encoding="utf-8")
    git(worktree, "add", "data")
    (worktree / ".gitattributes").write_text("data filter=fixture\n", encoding="utf-8")
    result = inspect_repository(worktree)
    assert result.unsafe and "filter attributes" in result.error


def test_cli_initializes_and_is_idempotent_when_clean(worktree, tmp_path, capsys):
    args = ["--repo", str(worktree)]
    assert main(["--repo", str(tmp_path), "repo", "inspect"]) == 2
    assert json.loads(capsys.readouterr().out)["valid"] is False
    assert main([*args, "repo", "init"]) == 2
    assert "--confirm" in capsys.readouterr().err
    assert main([*args, "repo", "inspect"]) == 0
    assert json.loads(capsys.readouterr().out)["dirty"] is False
    assert main([*args, "repo", "init", "--confirm"]) == 0
    assert json.loads(capsys.readouterr().out) == {"result": "initialized"}
    files = worktree / ".agentforge"
    before = {path.name: path.read_bytes() for path in files.iterdir()}
    assert set(before) == {"project.toml", "plan.json"}
    assert main([*args, "validate"]) == 0
    assert "1 milestones, 1 tasks" in capsys.readouterr().out
    assert main([*args, "repo", "init", "--confirm"]) == 2
    assert "dirty" in capsys.readouterr().err
    git(worktree, "add", ".agentforge")
    git(worktree, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-m", "Portable integration")
    assert main([*args, "repo", "init", "--confirm"]) == 0
    assert json.loads(capsys.readouterr().out) == {"result": "already_initialized"}
    assert before == {path.name: path.read_bytes() for path in files.iterdir()}
