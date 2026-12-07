"""Read-only agent diagnostics and explicit disposable fixture smoke."""

import json
import subprocess

from .agent_profiles import load_profiles, preflight
from .agent_smoke import fake_smoke
from .codex_adapter import probe_login
from .gate_engine import redact
from .providers import discover_cli, probe_ollama


def _show(payload: dict, status: int = 0) -> int:
    print(json.dumps(payload, indent=2, sort_keys=True))
    return status


def run_agents(args) -> int:
    if args.agent_command == "smoke":
        if not args.confirm:
            raise ValueError("Agent smoke requires --confirm")
        if args.provider != "fake":
            return _show({
                "status": "BLOCKED_EXTERNAL", "provider": args.provider,
                "detail": ("Verified containment and a reviewed disposable project are required"
                           if args.provider == "opencode"
                           else "Verified containment, subscription-only billing and exact cloud consent are required"),
            }, 3)
        try:
            return _show(fake_smoke())
        except subprocess.SubprocessError as exc:
            raise ValueError(f"Synthetic Git setup failed ({type(exc).__name__})") from exc
    if args.agent_command == "doctor":
        opencode = discover_cli("opencode", "run")
        codex = discover_cli("codex", "exec")
        return _show({
            "opencode": opencode.model_dump(), "codex": codex.model_dump(),
            "ollama": probe_ollama(args.ollama_endpoint, approved=args.allow_ollama).model_dump(),
            "codex_auth": probe_login(codex, args.codex_home).model_dump() if args.codex_home is not None else {
                "mode": "unknown", "billing": "unknown", "detail": "Use --codex-home for a managed login probe",
            },
            "provider_containment": "unverified",
        })
    path = args.config or (args.repo / ".agentforge" / "agents.example.toml")
    config = load_profiles(path)
    if args.agent_command == "list":
        return _show({
            "profiles": {key: {"provider": item.provider, "role": item.role,
                               "model": redact(item.model) if item.model else None}
                         for key, item in config.profiles.items()},
            "chains": {key: value.profiles for key, value in config.chains.items()},
            "legacy_architect": {key: "unsupported direct chat profile" for key in config.architect},
        })
    profile = config.profiles[args.profile].profile(args.profile)
    if profile.provider == "opencode":
        result = preflight(profile, cli=discover_cli("opencode", "run"),
                           ollama=probe_ollama(args.ollama_endpoint, approved=args.allow_ollama))
    elif profile.provider == "codex":
        cli = discover_cli("codex", "exec")
        auth = probe_login(cli, args.codex_home) if args.codex_home is not None else None
        result = preflight(profile, cli=cli, auth=auth)
    else:
        result = preflight(profile)
    return _show(result.model_dump(), 0 if result.status == "available" else 3)
