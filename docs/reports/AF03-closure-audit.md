# AF03 closure audit

Implementation under audit `a514de29811ae9999be07da66b54d60031f818c2`. Accepted master `e221ac075e45680b67a9970ae8fb086d641a69cc`. The real local fixture passed. The milestone remains open under the current scope.

## Saved desktop evidence

Run `0378cac5b2b34dea84b91e4246e1cab5`, image `sha256:3b7c1d4f940b9898753bc3677bc08a4162f4dc9bf814a54da976ede3397ef530`, OpenCode 2.4.3, Ollama 0.40.18, model `qwen3.5:9b` with inventory digest `56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90`. The writer record reports 46.204 seconds and request counts 3 received, 3 authorized, 3 forwarded and 3 completed. Each HTTP status was 200. Provider and frontend exits were 0, transport was COMPLETED, and provider usage reports 1614 input and 188 output tokens. The operator reported Execute exit 0.

The audit read the existing desktop state without running inference. It compared result and workspace evidence and recomputed the prepared request fingerprint and prompt digest. The preparation also matches the checked-out host policy digest. The result's approval digest matches the consumed marker `382ba12876de7dec0e1f0f3c332dac34cc2c0cdb395818335c40a8d686891161`. This is the execution approval. AF02 independently binds the gate context to its gate-approval digest `d6e1c7ea715fdcbe61a35c1a326548f45bb784e27fe46be943daaa8af5b5096a`.

The synthetic source HEAD was the empty-tree baseline `16dd993743fd3d46abd21072d8f2018828b2c537`, also the sole parent of candidate `8187d7d577a75fd70505b3daf9bb45561527bd57`. The candidate tree contains only mode `100644` file `result.txt`, blob `eca386f51bbe9df459d3def8a91f74e99caeab92`. Its exact bytes are `def answer():\n    return 42\n`, including final LF, with SHA256 `aecc013c518523ca22b7e3780f87002f5cae13fabc369f2f59a1faf7058f8c76`.

The audit used the existing AF02 evidence reader with the private local verifier key and authenticated the `bytes` gate receipt `aaa4717ed8dc4a0943c81bd984f4f36bb27d771f88c9e5d678a3788a3ceaa15d`, including artifact integrity. It returned PASS for fixture task T, attempt version 4, verification version 5, plan revision 1, the exact candidate and baseline, and an empty dependency set. The stored provider output digest `c0abc9ac953ec52aefea9b766534dec468d53dc719b07b1b083f375b06e26923` agrees between result and workspace records. The audit did not recompute it from raw provider output. The workspace probe was true, workspace state EVIDENCE_PERSISTED, and resources_removed true. Writer, probe, and exporter lifecycle records were REMOVED with no transport uncertainty. Cleanup was verified against those records. The private key and raw desktop artifacts remain in the desktop state directory.

The following SHA256 digests identify the exact saved records under the local `AgentForge/AF03LocalSmoke` state directory.

| Record | SHA256 |
|---|---|
| Request `prepare.json` | `a108f4ecf992d0426281bd451e24a4b474a7fbd1eff068fa36bf3268f23c7636` |
| Request `result.json` | `6da8fefb664b9b761af824fd3af6a8688dbeb69305b99b491862c375c80956d3` |
| Run `workspace.json` | `75a189bc6fe68b9057dc73c90cfd70d29df6d68704c3ae3ef07acbf33d428c19` |
| Writer `9c18e0316b3a4f75969a7eebeef2870c/execution.json` | `06cd6c011d2e88b38cee5c70aedebe8c8ec65e4b868a69ec0d997b46977b3d1b` |

## Original acceptance criteria

The rows follow [milestones/AF03.md](../../milestones/AF03.md). VERIFIED is limited to the evidence named in each row. Unit and synthetic tests establish code behavior within their test boundary.

| Criterion | Classification | Evidence and scope |
|---|---|---|
| AF03.01 typed request, result and events | VERIFIED | [agents.py](../../src/agentforge/agents.py#L89) defines the binding and event/result types. [Adapter protocol](../../src/agentforge/agents.py#L158) and [normalizer](../../src/agentforge/providers.py#L210). |
| AF03.01 deterministic fake adapter | VERIFIED | [FakeAdapter](../../src/agentforge/agents.py#L165) and [fake smoke](../../src/agentforge/agent_smoke.py), including independently verified FAIL and PASS. |
| AF03.01 stdout/stderr, timeout, cancellation and cleanup | VERIFIED | [Transport tests](../../tests/test_local_transport.py), [Docker recovery tests](../../tests/test_docker_backend.py), desktop attachment probe and saved local writer lifecycle. Live timeout and cancellation are covered by controlled tests only. |
| AF03.02 CLI version and available models | VERIFIED | [Discovery](../../src/agentforge/providers.py#L39), [Docker toolchain and model identity](../../src/agentforge/docker_backend.py) and [local inventory](../../src/agentforge/local_model_identity.py). Desktop provisioning and prepared identity confirm the selected toolchain and model. |
| AF03.02 JSON events normalized | VERIFIED | [normalize](../../src/agentforge/providers.py#L210) is used by [desktop persistence](../../src/agentforge/local_smoke.py#L106); the live result records EXITED and usage. |
| AF03.02 live smoke in a disposable repository | VERIFIED | Authenticated saved PASS evidence above and [trusted stopped export](../../src/agentforge/agent_smoke.py#L38). |
| AF03.03 installed Codex CLI and login mode | VERIFIED | Discovery and managed ChatGPT login observation in [AF03.03](AF03.03.md), with [probe_login](../../src/agentforge/codex_adapter.py#L42). This evidence is historical and does not establish billing. |
| AF03.03 worker workspace-write and architect read-only | IMPLEMENTED_UNVERIFIED | [CodexAdapter.run](../../src/agentforge/codex_adapter.py#L77) selects sandbox mode and owned worktree. Mocked invocation checks establish flags. Effective native sandbox, process and filesystem boundaries remain unverified. |
| AF03.03 exact cloud consent, no paid fallback and live outcome | BLOCKED_EXTERNAL | [CloudConsent](../../src/agentforge/codex_adapter.py#L53) checks exact binding and expiry. The adapter requires managed ChatGPT login and subscription evidence and rejects paid capability grants. Live verification remains blocked by enforceable billing evidence, an approved model and exact consent, and effective native containment. The repository has no production Codex launcher or desktop cloud execution workflow. |
| AF03.04 one task, scope, dependencies and latest gate failures | VERIFIED | [build_prompt](../../src/agentforge/prompt_builder.py#L121) and [_failures](../../src/agentforge/prompt_builder.py#L92) validate scope and consume authenticated caller-supplied failures. The fake repair path exercises the integration. A generic Docker caller must select the current attempt's failures. |
| AF03.04 context budget and provenance | VERIFIED | [build_prompt](../../src/agentforge/prompt_builder.py#L121) applies a deterministic byte limit, source provenance and omission/truncation metadata. |
| AF03.04 secret exclusion and logs treated as data | VERIFIED | [excerpt filtering](../../src/agentforge/prompt_builder.py#L52), known-pattern redaction and untrusted source labeling. This is scoped filtering and does not guarantee discovery of arbitrary secrets. |
| AF03.05 ordered profiles, attempts, timeout and budget | VERIFIED | [typed profiles](../../src/agentforge/agent_profiles.py#L36), [selection](../../src/agentforge/agent_profiles.py#L163) and [preflight](../../src/agentforge/agent_profiles.py#L105). Hard monetary budgets fail closed where telemetry is unavailable. Scheduler enforcement remains outside this criterion's implementation. |
| AF03.05 settings and capability preflight | VERIFIED | [preflight](../../src/agentforge/agent_profiles.py#L105) refuses missing configuration, authorization or effective capabilities. The desktop path separately verified the exact fixture image, model and containment. Preflight does not certify generic Docker launch readiness. |
| AF03.05 no automatic paid API escalation | VERIFIED | [profile selection](../../src/agentforge/agent_profiles.py#L163) and [Codex auth/billing guards](../../src/agentforge/codex_adapter.py#L77); no paid provider retry path is exposed. |
| Cross-cutting handoff: arbitrary approved task via generic Docker adapter | NOT_IMPLEMENTED | [OpenCodeAdapter.run](../../src/agentforge/providers.py#L272) needs a [ContainedLauncher](../../src/agentforge/providers.py#L130). [DockerBackend.run_workspace](../../src/agentforge/docker_backend.py#L206) is called by [local_smoke.execute](../../src/agentforge/local_smoke.py#L84), which fixes the empty source, prompt and artifact. The generic launch protocol has no Docker implementation in this flow. |

## Minimum integration before AF04 uses the local backend

1. Implement or wire a concrete local Docker adapter behind `Adapter.run`. Bind the exact `AgentRequest` and generated context to the approved plan, baseline and dependency snapshot, worktree ownership, scope, toolchain, image, model and limits. Route the implementation through trusted preflight, with no scheduler or paid fallback.
2. Materialize the approved candidate snapshot into an owned container workspace. Provide scoped writable paths and independent verification of protected paths, additions, modifications and deletions. Validate a bounded export after confirmed writer termination and apply it through the existing AF02 checkpoint and gate path. Preserve diagnostics, attempt uncertainty, cancellation and recovery.
3. Exercise the generic path with a second, nonempty synthetic task that differs from the original hardcoded fixture. Verify controlled out-of-scope rejection and cancellation/recovery, then obtain operator approval for a live local run and authenticate its AF02 evidence.

## Proposed scope revision for approval

Keep AF03.03's typed adapter, managed login discovery, exact consent checks, fail-closed billing rules, and mocked invocation tests in AF03. Move production Codex containment, operator consent and billing workflow, and live Codex verification to an explicitly decomposed AF07 task. [AF07 roadmap](../ROADMAP.md)

The proposed AF07 acceptance criteria preserve verified native containment for both roles, denied filesystem/network canaries, independent process reconciliation, provider-managed authentication, enforceable subscription-only usage excluding paid API and credit fallback, exact expiring consent bound to provider, profile, context and limits, and one independently checked synthetic live smoke. Keep Codex unavailable until all apply. The generic local integration above stays a prerequisite for AF04 use. The proposal does not change the portable plan, milestone files, existing acceptance records, or current blocker classification.

Recommended order: independently review this evidence and the proposed scope change, secure explicit approval of the scope decision, implement and verify the generic local handoff under separate authorization, then request AF03 acceptance under the approved scope. Without a revision, resolve the existing live Codex requirement under AF03 before closing it. Start AF04 only after acceptance and its normal authorization.

Locked Windows Python 3.12.13 regression ran with cleared PYTHONPATH. Dev+core passed 252 tests in 181.88 seconds, and dev-only passed 46 with 19 skipped in 10.27 seconds. Ruff, whitespace and protected-path comparison passed. This checkpoint changes reports only.
