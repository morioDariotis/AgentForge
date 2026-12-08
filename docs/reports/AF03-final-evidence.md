# AF03 final closure evidence

Status **READY_FOR_INDEPENDENT_ACCEPTANCE** under AgentForge portable plan revision **2**. The audited implementation is `06bfedb424eed524279f2e4ff26328e5b4d80d35`. The accepted master checkpoint under review remains `e221ac075e45680b67a9970ae8fb086d641a69cc`. This is a report for the independent reviewer and records no acceptance.

## Desktop generic preservation fixture

| Identifier | Value |
|---|---|
| Fixture ID | `221e9b2313f24fea9a8a3f377ac89db4` |
| Run ID | `e4b8c64b37d108f4643fd5f130ad465e` |
| Synthetic fixture plan revision | `1` |
| Baseline and sole candidate parent | `55f1834b875e5f8b2fffd07d34aacd16e86bbe20` |
| Candidate | `e2c076afb7ff15f88ec76345340cc5d30705cf34` |
| Exact consumed execution approval | `056c8803c4db6d1a631be8cda39a246119fcca2fe1f070e542008708072ed30a` |
| Independently bound AF02 gate approval | `7d78042e0d85ebda178098d33d079a1d4e262fca7c1dacada74b7f13071881b1` |
| Final AF02 composition digest | `46b3b7b3628c7516ae03b89f56b0b285831e6c2956997664d0e505a30f2a3098` |
| Image | `sha256:487991a7179f2430fb303c24ca963a6aa2ab58f789889a0d8d572f18f07c27fc` |
| Writer | `01df41f3befe4d38af6ae0eea2533a37` |

The verified workspace and writer records report OpenCode 2.4.3, Ollama 0.40.18, `qwen3.5:9b` at inventory digest `56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90`. The run lasted 19.125 seconds, with 5 received, 5 authorized, 5 forwarded and 5 completed requests, all HTTP 200. Provider and frontend exited 0, the provider reported EXITED, and the transport was COMPLETED. The provider reported 2037 input and 621 output tokens. The operator reported Execute exit 0.

The baseline Git HEAD was verified against the request, and Git showed exactly two changes. The raw candidate blob for `work/note.txt` is exactly `revised\n`, and the added blob for `work/added.txt` is exactly `added\n`. The blobs for `work/obsolete.txt` and `AGENTS.md` match their baseline bytes. AF02 independently observed the owned worktree clean at the exact candidate and recomputed its composition. The approval digest matched the trusted `preview.json` and consumed marker. Rechecks covered the request, prompt, source implementation policy digest, gate approval, initial composition and the exact seed reconstructed from Git. The consumed marker's recorded modification time precedes expiry, and the approval contains no deletion grants.

| File | Result | SHA256 |
|---|---|---|
| `work/note.txt` | Modified | `6b28b11ae6e6b18c2a6647eb2ad478b67c24d78f6bbe46a629a4320d25563bfb` |
| `work/added.txt` | Added | `3428719b7688c78a0cc8ba4b9e80b4e464c815fbccfd4b20695a15ffcefc22af` |
| `work/obsolete.txt` | Preserved | `abdcccf4a6a5fae3da2c8232d6fbf33b61d5db886742c35218e724b8e5c6b0e0` |
| `AGENTS.md` | Preserved | `4378f5f8c155589bc148ca4213669f0b620dd18942e10450eae5779ce6c59beb` |

### Authenticated AF02 receipts

The existing `EvidenceStore.read` authenticated all four manifest HMACs and receipt digests with the local verifier key. The file gate receipts declare zero additional artifacts. Git provided the independent byte check above. Each signed context matched fixture plan revision 1, attempt version 4, the exact candidate, baseline, composition and gate approval, and the empty dependency set. The declared required file gates, definition and policy digests, approved content predicates and exact runtime attachment events were verified. Each attachment event immediately follows the corresponding signed verification version. Runtime state remains VERIFYING, with no pending verification or acceptance.

| Gate | Receipt ID | Receipt digest | Verification version | Outcome |
|---|---|---|---|---|
| note | `04df306c65ed4615a88796632554fc5a` | `bab8a693bb15a54f09b3505ef9ced7b9049f36a0a12c59b020a911d2a189851b` | 5 | PASS |
| addition | `0e47ce5d3cbc4458991543b29442c4e6` | `c6917383164eddb808f2fba250c0caa029ba657123ddc0a69fb9ee6724bcf648` | 6 | PASS |
| preservation | `d055852ebad54bb4aec014451c5497e6` | `21823062d37a5d8a4cec748586557524a1285e07e866faf850750a7da64c0fa4` | 7 | PASS |
| protected | `7b8533dd32af419288970554c63c73d7` | `d2fe4060bce6e940710dca0d7a5f07df8e4aa48c52584d297ebf15a120ec179c` | 8 | PASS |

The workspace probe passed. Workspace state was EVIDENCE_PERSISTED and resources_removed true. Writer, probe and exporter lifecycle records were REMOVED with no transport uncertainty. The host writer marker was absent. These are checks of saved lifecycle evidence. The audit did not contact Docker or the model. The evidence key and original artifacts remain in the desktop state directory.

Saved-record SHA256 digests are `e5ba4abac7e44fc5bfb49850ef0dfa5ae44d7a9ed0653b5ab93e657c80fcc5c5` for `preview.json`, `47c55a83ea59dc446c125239d65e6da39215319f76b35d6db10c82f948226bdf` for `workspace.json`, and `91ab19b70754362c039bd2cf05f64b76df1547eb5eb54f37b32e2ba2027cf986` for writer `execution.json`.

## Acceptance audit against approved revision 2

The scope is the [revision-2 portable plan](../../.agentforge/plan.json) and [AF03 specification](../../milestones/AF03.md). The earlier [revision-1 audit](AF03-closure-audit.md), [approved scope revision](AF03-plan-revision-2.md) and original synthetic receipt retain their recorded bindings. Neither synthetic fixture is rebound to AgentForge revision 2.

| Criterion | Finding |
|---|---|
| AF03.01 typed request, result and events | VERIFIED. [Contract and types](../../src/agentforge/agents.py#L89), implemented generic and fake adapters, live normalized result and controlled transport tests. |
| AF03.01 deterministic fake adapter | VERIFIED. [Fake adapter](../../src/agentforge/agents.py#L165) and controlled fake smoke with independent FAIL and PASS. |
| AF03.01 stdout/stderr, timeout, cancellation and cleanup | VERIFIED. [Transport](../../tests/test_local_transport.py) and [recovery](../../tests/test_docker_backend.py) tests cover controlled failures. The live attachment, writer diagnostics, completed exchange counters and cleanup records cover the successful desktop path. |
| AF03.02 CLI and model discovery | VERIFIED. [Toolchain and model identity](../../src/agentforge/local_model_identity.py) and the approved and observed desktop OpenCode/Ollama/model identity above. |
| AF03.02 normalized JSON events | VERIFIED. [Normalizer](../../src/agentforge/providers.py#L210), live provider outcome and usage, and [generic receipt integration](../../src/agentforge/docker_adapter.py). |
| AF03.02 live disposable smoke | VERIFIED. Both the original fixture and the generic preservation fixture have authenticated independent evidence. The second fixture uses the actual `Adapter.run` Docker path with a nonempty committed baseline. |
| AF03.03 typed adapter, CLI and managed login discovery | VERIFIED. [Adapter](../../src/agentforge/codex_adapter.py) and previously observed CLI help and managed ChatGPT login status in [AF03.03](AF03.03.md). Login discovery establishes its reported mode only. |
| AF03.03 exact consent, fail-closed billing and containment guards, no paid fallback | VERIFIED in controlled checks of the [adapter guards](../../src/agentforge/codex_adapter.py#L77), [launch proof checks](../../src/agentforge/providers.py#L154), and [Codex tests](../../tests/test_codex_adapter.py). The reviewed controls block missing or stale consent, unapproved capabilities or unresolved billing. |
| AF03.03 controlled worker and architect invocation, production execution and escalation disabled | VERIFIED. The audit exercised both roles in a read-only Python harness with a stub launcher that returned synthetic JSONL. It checked the exact worktree argument, worker `workspace-write` and architect `read-only`, stdin, JSON/noninteractive flags, disabled workspace networking and absence of a full-access fallback. The archived architect test and [local chain rejection](../../src/agentforge/agent_profiles.py#L81) provide persistent coverage. Production native containment and cloud execution were outside this controlled check. |
| AF03.04 one task, scope, dependencies and latest gate failures | VERIFIED. [Prompt builder and receipt binding](../../src/agentforge/prompt_builder.py#L92), including controlled repair. Generic preview binds the live prompt and the exact active task and candidate. |
| AF03.04 bounded context and provenance | VERIFIED. [Deterministic budget and provenance](../../src/agentforge/prompt_builder.py#L121) and [tests](../../tests/test_prompt_builder.py). |
| AF03.04 secret exclusion and logs treated as data | VERIFIED for the implemented [scope and redaction rules](../../src/agentforge/prompt_builder.py#L52), including unknown data as untrusted context. Secret filtering remains bounded by the implemented path and redaction checks. |
| AF03.05 ordered profiles, attempts, timeout and budget | VERIFIED. [Typed profiles and bounded local chain](../../src/agentforge/agent_profiles.py) and [chain tests](../../tests/test_agent_profiles.py). Unsupported hard monetary budgets fail closed. |
| AF03.05 capability and settings preflight | VERIFIED. [Preflight](../../src/agentforge/agent_profiles.py#L107), exact governed generic preview, and live workspace probe. |
| AF03.05 no automatic paid API escalation | VERIFIED. The default chain ends after its local profiles and hands off to human review. Codex escalation is rejected. [Plan revision decision](AF03-plan-revision-2.md). |

## Supported boundary and next decision

- Live deletion is unsupported for the verified Qwen/OpenCode tool catalog and is blocked before inference. The controlled adapter deletion test, exact deletion approval, stopped-export validation and independent absence gate remain valid. [Capability evidence](AF03-provider-capability.md).
- Production Codex, effective native containment, enforceable subscription-only billing, operator cloud consent, live verification and cloud escalation are deferred to AF07. AF07 remains outside the runnable DAG until decomposition is approved. [AF07 specification](../../milestones/AF07.md).
- The generic path currently uses independently approved file gates. An isolated command/test verifier is required before the AF04 recursive pilot, with separately verified process termination and candidate-bound evidence. [AF04 handoff](AF03-plan-revision-2.md#af04-handoff).

Request independent milestone acceptance against revision 2 and this reviewed implementation. Leave master at the accepted AF02 checkpoint and wait for acceptance and separate AF04 authorization.

Final locked Windows CPython 3.12.13 checks ran with cleared PYTHONPATH and the existing locked environments. Dev+core passed 280 tests in 246.52 seconds. Dev-only passed 46 with 21 skipped in 11.50 seconds. Ruff, portable plan validation, Git whitespace and protected-path comparison passed. The closure checkpoint changes reports only.
