import hashlib
import subprocess
import sys
from importlib import import_module
from pathlib import Path
from threading import Event

import pytest

pytest.importorskip("pydantic")
agents = import_module("agentforge.agents")
runtime = import_module("agentforge.runtime")
worktree = import_module("agentforge.worktree")
gate = import_module("agentforge.gate_engine")


@pytest.fixture
def worker(tmp_path):
    source, registry = tmp_path / "source", tmp_path / "registry"
    source.mkdir()
    registry.mkdir()
    git = ["git", "-C", str(source)]
    subprocess.run([*git, "init", "-b", "fixture"], check=True, capture_output=True)
    subprocess.run([*git, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "--allow-empty", "-m", "Fixture"], check=True, capture_output=True)
    baseline = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    manager = worktree.Worktrees(registry)
    request = agents.AgentRequest(
        project_id="fixture", task_id="T", attempt_version=1, scope=("result.txt",),
        candidate=runtime.Candidate(sha=baseline, baseline_sha=baseline, plan_revision=1),
        owned=manager.create(source, baseline),
        profile=agents.AgentProfile(id="fixture", provider="fake",
                                    limits=agents.Limits(timeout=2, output_bytes=100, context_bytes=100)),
        context_digest=hashlib.sha256(b"fixture").hexdigest(),
    )
    return manager, request


@pytest.mark.parametrize(("scenario", "expected"), [
    ("success", "EXITED"), ("failure", "IMPLEMENTATION_FAILURE"), ("misleading", "IMPLEMENTATION_FAILURE"),
    ("malformed", "MALFORMED"), ("timeout", "TIMEOUT"), ("external", "BLOCKED_EXTERNAL"),
    ("permission", "PERMISSION_REQUIRED"), ("cancel", "CANCELLED"), ("uncertain", "INFRA_ERROR"),
])
def test_fake_observations(worker, scenario, expected):
    manager, request = worker
    records = []
    adapter = agents.FakeAdapter(manager, scenario, (("result.txt", "fixture"),))
    result = adapter.run(request, b"fixture", records.append, Event())
    assert result.outcome == expected
    assert [record.sequence for record in records] == list(range(1, len(records) + 1))
    assert result.process == "uncertain" if scenario == "uncertain" else result.process != "uncertain"
    if scenario == "success":
        assert (Path(request.owned.root) / "result.txt").read_text() == "fixture"
    if scenario == "misleading":
        assert any(record.text == "PASS" for record in records) and result.exit_code == 1


@pytest.mark.parametrize(("code", "limit", "timeout", "expected"), [
    ("print('print')", 100, 2, "EXITED"),
    ("print('x' * 1000)", 10, 2, "LIMIT"),
    ("import time; time.sleep(2)", 100, 0.1, "TIMEOUT"),
])
def test_bounded_controlled_process(tmp_path, code, limit, timeout, expected):
    result = gate.LocalExecutor().run(
        (sys.executable, "-I", "-S", "-c", code), tmp_path, timeout, limit, Event(), supervise_group=True,
    )
    assert result.status == expected
    if expected != "EXITED":
        assert result.process_state == "UNCERTAIN"


def test_prelaunch_failure_and_cancellation(tmp_path):
    argv = (str(tmp_path / "missing.exe"),)
    executor = gate.LocalExecutor()
    assert executor.run(argv, tmp_path, 1, 100, Event()).process_state == "NOT_STARTED"
    cancelled = Event()
    cancelled.set()
    assert executor.run(argv, tmp_path, 1, 100, cancelled).status == "INTERRUPTED"
