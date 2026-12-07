import hashlib
from datetime import UTC, datetime, timedelta
from importlib import import_module
from threading import Event

import pytest

pytest.importorskip("pydantic")
agents = import_module("agentforge.agents")
codex = import_module("agentforge.codex_adapter")
providers = import_module("agentforge.providers")
runtime = import_module("agentforge.runtime")
worktree = import_module("agentforge.worktree")


@pytest.fixture
def binding():
    grant = agents.CapabilityGrant(capability="cloud", scope="reviewed manifest")
    profile = agents.AgentProfile(
        id="codex-fixture", provider="codex", role="architect", model="selected",
        limits=agents.Limits(timeout=2, output_bytes=4096, context_bytes=1024),
        requested=(grant,), approvals=(agents.CapabilityApproval(grant=grant, decision_ref="fixture:approval"),),
    )
    request = agents.AgentRequest(
        project_id="fixture", task_id="T", attempt_version=7, scope=(), profile=profile,
        candidate=runtime.Candidate(sha="a" * 40, baseline_sha="b" * 40, plan_revision=1),
        owned=worktree.OwnedWorktree("repository", "owned", "fixture", "b" * 40),
        context_digest=hashlib.sha256(b"reviewed").hexdigest(),
    )
    consent = codex.CloudConsent(
        provider="codex", profile_digest=providers.fingerprint(profile), request_digest=providers.fingerprint(request),
        project_id=request.project_id, manifest_digest=request.context_digest,
        decision_ref="fixture:consent", expires=datetime.now(UTC) + timedelta(minutes=5),
    )
    cli = providers.CliProbe(executable="fixture-codex", version="fixture-v2", flags=(
        "--json", "--sandbox", "--ephemeral", "--ignore-user-config", "--model", "--cd", "--config",
    ))
    return request, consent, cli


def test_login_status_does_not_infer_billing():
    result = codex.classify_login(0, "Logged in using ChatGPT")
    assert (result.mode, result.billing) == ("chatgpt", "unknown")
    assert codex.classify_login(1, "Error loading configuration").mode == "unknown"
    assert codex.classify_login(0, "Logged in using an API key").billing == "api"


def test_missing_consent_or_unknown_billing_blocks_before_launch(binding):
    request, consent, cli = binding
    observation = codex.AuthObservation(mode="chatgpt")
    adapter = codex.CodexAdapter(cli, observation)
    assert adapter.run(request, b"reviewed", lambda _: None, Event()).outcome == "PERMISSION_REQUIRED"
    adapter = codex.CodexAdapter(cli, observation, consent)
    result = adapter.run(request, b"reviewed", lambda _: None, Event())
    assert result.outcome == "BLOCKED_EXTERNAL" and result.block.kind == "authentication"
    changed = request.model_copy(update={"attempt_version": 8})
    assert adapter.run(changed, b"reviewed", lambda _: None, Event()).outcome == "PERMISSION_REQUIRED"


def test_mocked_contained_architect_uses_jsonl_and_read_only(binding):
    request, consent, cli = binding

    class FixtureLauncher:
        def probe(self, request, launch):
            return providers.LaunchProof(
                request_digest=providers.fingerprint(request), launch_digest=providers.fingerprint(launch),
                protected_probe="fixture:protected", process_probe="fixture:tree",
                observations=tuple(agents.CapabilityEvidence(
                    grant=(request.profile.requested[0] if name == "cloud"
                           else agents.CapabilityGrant(capability=name, scope="*")),
                    effective="allowed" if name == "cloud" else "denied", probe_ref=f"fixture:{name}",
                ) for name in agents.CAPABILITIES),
            )

        def launch(self, request, launch, proof, cancel):
            assert launch.stdin == "reviewed" and "read-only" in launch.argv
            assert "--json" in launch.argv and "--dangerously-bypass-approvals-and-sandbox" not in launch.argv
            return providers.ProcessResult(
                "EXITED", 0, stdout=b'{"type":"item.completed","item":{"type":"agent_message","text":"fixture"}}\n'
                b'{"type":"turn.completed","usage":{"input_tokens":8,"output_tokens":3}}\n',
                process_state="COMPLETED",
            )

    auth = codex.AuthObservation(mode="chatgpt", billing="subscription", billing_evidence="fixture:subscription")
    adapter = codex.CodexAdapter(cli, auth, consent, FixtureLauncher())
    events = []
    result = adapter.run(request, b"reviewed", events.append, Event())
    assert result.outcome == "EXITED" and result.usage.input_tokens == 8
    assert any(event.text == "fixture" for event in events)
