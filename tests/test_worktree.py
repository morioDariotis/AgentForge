import hashlib
import os
import subprocess
from dataclasses import replace
from importlib import import_module
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
worktree = import_module("agentforge.worktree")
runtime = import_module("agentforge.runtime")
engine = import_module("agentforge.gate_engine")
spec = import_module("agentforge.gate_spec")
portable = import_module("agentforge.portable")


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def fixture(tmp_path):
    root = tmp_path / "source"
    registry = tmp_path / "owned"
    root.mkdir()
    registry.mkdir()
    (root / "src").mkdir()
    (root / "tests").mkdir()
    (root / "src" / "before.txt").write_text("baseline", encoding="utf-8")
    (root / "tests" / "test_base.py").write_text("assert True\n", encoding="utf-8")
    git(root, "init", "-b", "fixture")
    git(root, "add", ".")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Fixture")
    baseline = git(root, "rev-parse", "HEAD")
    return root, worktree.Worktrees(registry), baseline


def test_isolated_checkpoint_preserves_dirty_source_and_cleanup(fixture):
    source, service, baseline = fixture
    dirty = source / "src" / "before.txt"
    dirty.write_text("source-only edit", encoding="utf-8")
    git(source, "add", "src/before.txt")
    dirty.write_text("also unstaged", encoding="utf-8")
    before = git(source, "status", "--porcelain")
    owned = service.create(source, baseline)
    root = Path(owned.root)
    git(root, "mv", "src/before.txt", "src/after.txt")
    (root / "src" / "extra.txt").write_text("new", encoding="utf-8")
    changes = service.inspect(owned)
    assert any(item.previous == "src/before.txt" and item.path == "src/after.txt" for item in changes)
    assert any(item.path == "src/extra.txt" and item.status == "??" for item in changes)
    with pytest.raises(worktree.GateError, match="confirmed|confirmation|requires"):
        service.cleanup(owned)
    with pytest.raises(worktree.GateError, match="changed worktree"):
        service.cleanup(owned, confirmed=True)
    sha = service.checkpoint(owned, ("src",), "Candidate")
    candidate = runtime.Candidate(sha=sha, baseline_sha=baseline, plan_revision=1)
    assert service.observe(owned, candidate, ("src",)).changed_paths == (
        "src/after.txt", "src/before.txt", "src/extra.txt",
    )
    assert git(source, "status", "--porcelain") == before
    assert dirty.read_text(encoding="utf-8") == "also unstaged"
    assert git(source, "branch", "--show-current") == "fixture"
    assert git(source, "rev-parse", "HEAD") == baseline
    service.cleanup(owned, confirmed=True)
    assert not root.exists()
    assert git(source, "rev-parse", owned.branch) == sha


def test_branch_collision_and_ownership(fixture):
    source, service, baseline = fixture
    owned = service.create(source, baseline, branch="af-candidate/shared")
    with pytest.raises(worktree.GateError, match="worktree"):
        service.create(source, baseline, branch="af-candidate/shared")
    with pytest.raises(worktree.GateError, match="ownership"):
        service.inspect(replace(owned, branch="af-candidate/other"))
    assert service.inspect(owned) == ()


@pytest.mark.parametrize("name", ["tests/test_base.py", "outside.txt", "src/.gitattributes"])
def test_protected_and_out_of_scope_edits(fixture, name):
    source, service, baseline = fixture
    owned = service.create(source, baseline)
    path = Path(owned.root) / name
    path.write_text("candidate modification", encoding="utf-8")
    with pytest.raises(worktree.GateError, match="Protected|outside approved scope"):
        service.checkpoint(owned, ("src", "tests"), "Refused")
    assert git(Path(owned.root), "rev-parse", "HEAD") == baseline


def test_rename_checks_both_ends_and_deletions(fixture):
    source, service, baseline = fixture
    owned = service.create(source, baseline)
    root = Path(owned.root)
    git(root, "mv", "tests/test_base.py", "src/renamed.py")
    (root / "src" / "before.txt").unlink()
    assert any(item.path == "src/before.txt" and "D" in item.status for item in service.inspect(owned))
    with pytest.raises(worktree.GateError, match="Protected"):
        service.checkpoint(owned, ("src",), "Refused")


def test_unsafe_link_and_missing_snapshot(fixture, tmp_path):
    source, service, baseline = fixture
    owned = service.create(source, baseline)
    missing = runtime.Candidate(sha="0" * 40, baseline_sha=baseline, plan_revision=1)
    with pytest.raises(worktree.GateError, match="rev-parse"):
        service.observe(owned, missing, ("src",))
    root = Path(owned.root)
    link = root / "src" / "link"
    outside = tmp_path / "outside"
    outside.mkdir()
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(outside, target_is_directory=True)
    try:
        with pytest.raises(ValueError, match="link or reparse"):
            service.inspect(owned)
    finally:
        link.rmdir() if os.name == "nt" else link.unlink()


def test_failed_checkpoint_does_not_change_source_or_candidate_head(fixture):
    source, service, baseline = fixture
    owned = service.create(source, baseline)
    with pytest.raises(worktree.GateError, match="No candidate changes"):
        service.checkpoint(owned, ("src",), "No changes")
    assert git(source, "rev-parse", "HEAD") == git(Path(owned.root), "rev-parse", "HEAD") == baseline


def test_same_size_and_mtime_cannot_hide_candidate_bytes(fixture, tmp_path):
    source, service, baseline = fixture
    owned = service.create(source, baseline)
    root = Path(owned.root)
    path = root / "src/before.txt"
    path.write_bytes(b"BAD!")
    sha = service.checkpoint(owned, ("src",), "Rejected candidate")
    candidate = runtime.Candidate(sha=sha, baseline_sha=baseline, plan_revision=1)
    git(root, "config", "core.trustctime", "false")
    git(root, "config", "core.checkStat", "minimal")
    old_mtime = path.stat().st_mtime_ns - 10_000_000_000
    os.utime(path, ns=(old_mtime, old_mtime))
    git(root, "update-index", "--refresh")
    path.write_bytes(b"GOOD")
    os.utime(path, ns=(old_mtime, old_mtime))
    assert git(root, "ls-files", "-v", "--", "src/before.txt") == "H src/before.txt"
    assert git(root, "status", "--porcelain=v1", "--untracked-files=all", "--ignored") == ""
    with pytest.raises(spec.GateError, match="content differs"):
        service.observe(owned, candidate, ("src",))

    declaration = portable.GateSpec(id="bytes", type="file")
    gate = spec.FileGate(
        id=declaration.id, declaration_digest=runtime.gate_digest(declaration),
        required=True, timeout=1, max_output=512, max_bytes=512,
        path="src/before.txt", predicate="sha256", sha256=hashlib.sha256(b"GOOD").hexdigest(),
    )
    context = engine.GateContext(
        project_id="fixture", task_id="T", attempt_version=1, candidate=candidate, dependencies={},
        composition_digest=service.composition(owned, candidate, ()).digest,
    )
    store = engine.EvidenceStore(tmp_path, b"fixture verifier key only for tests" * 2)
    receipt = engine.GateEngine(store, engine.LocalExecutor()).run(
        context, declaration, gate, spec.ExecutionPolicy(max_timeout=2, max_output=512),
        lambda: service.observe(owned, candidate, ("src",)),
    )
    assert store.read(receipt).outcome == "ERROR"


def test_explicit_crlf_checkout_matches_lf_blob_on_windows_and_posix(fixture):
    source, service, _ = fixture
    (source / ".gitattributes").write_bytes(b"src/*.txt text eol=crlf\n")
    (source / "src/before.txt").write_bytes(b"one\ntwo\n")
    git(source, "add", ".")
    git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "CRLF baseline")
    baseline = git(source, "rev-parse", "HEAD")
    owned = service.create(source, baseline)
    path = Path(owned.root) / "src/before.txt"
    assert path.read_bytes() == b"one\r\ntwo\r\n"
    candidate = runtime.Candidate(sha=baseline, baseline_sha=baseline, plan_revision=1)
    assert service.observe(owned, candidate, ("src",)).candidate == candidate


def test_unsupported_checkout_transform_is_rejected(fixture):
    source, service, _ = fixture
    (source / ".gitattributes").write_bytes(b"src/*.txt ident\n")
    git(source, "add", ".gitattributes")
    git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Ident baseline")
    baseline = git(source, "rev-parse", "HEAD")
    owned = service.create(source, baseline)
    candidate = runtime.Candidate(sha=baseline, baseline_sha=baseline, plan_revision=1)
    with pytest.raises(spec.GateError, match="Unsupported Git content transformation"):
        service.observe(owned, candidate, ("src",))
