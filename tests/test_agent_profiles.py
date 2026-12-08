import json
from importlib import import_module
from pathlib import Path

import pytest

from agentforge.cli import main

pytest.importorskip("pydantic")
profiles = import_module("agentforge.agent_profiles")
providers = import_module("agentforge.providers")
smoke = import_module("agentforge.agent_smoke")
ROOT = Path(__file__).resolve().parents[1]


def test_illustrative_toml_and_chain_preserve_order():
    config = profiles.load_profiles(ROOT / ".agentforge/agents.example.toml")
    assert config.chains["default"].profiles == ("local_fast", "local_strong")
    assert config.profiles["local_fast"].profile("local_fast").provider == "opencode"
    assert config.architect["local"].provider == "ollama"
    history = tuple(profiles.AttemptObservation(profile_id="local_fast", outcome=outcome)
                    for outcome in ("BLOCKED_EXTERNAL", "PERMISSION_REQUIRED", "IMPLEMENTATION_FAILURE"))
    assert profiles.select_profile(config, "default", history).id == "local_fast"
    assert profiles.select_profile(config, "default", (*history, history[-1])).id == "local_strong"


def test_local_chain_exhaustion_hands_off_to_human_and_rejects_codex_escalation():
    config = profiles.load_profiles(ROOT / ".agentforge/agents.example.toml")
    failures = tuple(profiles.AttemptObservation(profile_id=key, outcome="IMPLEMENTATION_FAILURE")
                     for key in ("local_fast", "local_fast", "local_strong"))
    assert profiles.select_profile(config, "default", failures) is None
    with pytest.raises(ValueError, match="Codex escalation is disabled"):
        profiles.Profiles.model_validate_json(
            '{"profiles":{"cloud":{"provider":"codex","auth":"chatgpt"}},'
            '"chains":{"default":{"profiles":["cloud"]}}}',
        )


def test_invalid_chain_and_hard_budget_fail_closed():
    with pytest.raises(ValueError, match="unique"):
        profiles.Profiles.model_validate_json(
            '{"profiles":{"fixture":{"provider":"fake"}},"chains":{"default":{"profiles":["fixture","fixture"]}}}',
        )
    profile = profiles.ProfileEntry(provider="fake", hard_budget_microunits=2).profile("fixture")
    assert profiles.preflight(profile).status == "quota_or_budget_exhaustion"


def test_codex_preflight_consent_and_billing_are_separate():
    profile = profiles.ProfileEntry(provider="codex", auth="chatgpt", model="selected").profile("fixture")
    cli = providers.CliProbe(executable="fixture", version="fixture-v2", flags=(
        "--json", "--sandbox", "--ephemeral", "--ignore-user-config", "--model", "--cd", "--config",
    ))
    assert profiles.preflight(profile, cli=cli).status == "missing_consent"
    assert profiles.preflight(profile, cli=cli, consent=True).status == "authentication_failure"
    auth = profiles.AuthObservation(mode="chatgpt", billing="subscription", billing_evidence="fixture")
    assert profiles.preflight(profile, cli=cli, consent=True, auth=auth).status == "missing_capability"
    grant = profiles.CapabilityGrant(capability="cloud", scope="fixture")
    approval = profiles.CapabilityApproval(grant=grant, decision_ref="fixture")
    scoped = profile.model_copy(update={"requested": (grant,), "approvals": (approval,)})
    assert profiles.preflight(scoped, cli=cli, consent=True, auth=auth).status == "unknown_effective_capabilities"
    observations = (profiles.CapabilityEvidence(grant=grant, effective="allowed", probe_ref="fixture"), *(
        profiles.CapabilityEvidence(
            grant=profiles.CapabilityGrant(capability=name, scope="*"), effective="denied", probe_ref="fixture",
        )
        for name in profiles.CAPABILITIES if name != "cloud"
    ))
    result = profiles.preflight(scoped, cli=cli, consent=True, auth=auth, effective=observations)
    assert result.status == "unknown_effective_capabilities"
    assert "exact invocation" in result.detail


def test_cli_lists_without_loading_runtime_and_refuses_unconfirmed_smoke(capsys):
    assert main(["--repo", str(ROOT), "agents", "list"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["chains"]["default"][0] == "local_fast"
    assert main(["agents", "smoke", "--provider", "opencode"]) == 2
    assert "requires --confirm" in capsys.readouterr().err
    assert main(["agents", "smoke", "--provider", "codex", "--confirm"]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED_EXTERNAL"


def test_fake_integration_runs_independent_verification():
    result = smoke.fake_smoke()
    assert result["gate_outcomes"] == ["FAIL", "PASS"]
    assert result["events"] == 6 and result["repair_used_authenticated_evidence"]
    assert result["fixture_acceptance_persisted"]
