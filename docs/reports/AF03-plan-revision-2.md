# AF03 local-first plan revision

Decision `AF03-local-first`. The architect approved the generic fixture split, and the project owner approved deferring production cloud integration and escalation to AF07 in the current AF03 scope instruction. The decision does not accept AF03 or approve any live inference.

| Audit field | Value |
|---|---|
| Approved source base | `0df54bfa5aafbe47ba56945ed572b9b8f687e6d5` |
| Separate fixture checkpoint | `ea7ac036566b3a8d836f3dfb52ff3ab159d2ffaa` |
| Accepted baseline | `e221ac075e45680b67a9970ae8fb086d641a69cc` |
| Portable plan revision | `1 → 2`, schema version 1 |
| Approved plan SHA256 | `5d5653109cb58aabf10d2e354af46baf79bb6383123e4e325d90ae261fd08535` |
| Canonical proposal digest with the accepted baseline | `6ed75b827d19f3e39c427be4778cce39331e587ec199fce69d568ddde51e11cd` |

The portable revision replaces only AF03.03's objective and acceptance text. It retains the typed adapter, discovery, consent, billing and fail-closed guards, and controlled invocation tests. No tasks, milestones, dependencies or gates were added or removed. The [AF07 specification](../../milestones/AF07.md) and [roadmap](../ROADMAP.md) carry production containment, enforceable subscription-only billing, operator consent, live verification and cloud escalation outside the runnable DAG. The approved deferral leaves cloud execution unavailable. The default profile chain now contains only local profiles, and configuration rejects Codex escalation chains pending AF07 verification.

## Revision and evidence handling

The tracked revision is the approved portable plan change. There was no active AgentForge runtime database in this worktree to migrate. In an isolated runtime, the canonical proposal preview compared the old and new graph, identified only AF03.03 as changed, and applied revision 2 using `RuntimeStore.revise_plan`. The append-only event retained the proposal ID, digest, and decision. The revision-1 event remained readable. The baseline and dependency graph were preserved.

For any existing runtime, apply the exact revision through the [contracted](../CONTRACTS.md) proposal flow using its own current baseline and compare-and-apply version. Finish or explicitly reconcile active attempts and incomplete verification before applying it. The runtime keeps earlier acceptance events and marks prior accepted task state stale for the new revision. AF00–AF02's historical Git acceptance reports and evidence stay bound to the exact earlier revision and candidate. The original local AF03 smoke likewise remains evidence of its recorded synthetic attempt. This checkpoint does not reissue, migrate, or rebind any historical receipt or approval.

## AF04 handoff

The initial escalation policy is ordered local profiles with independent capability checks, followed by human review when the local chain is exhausted. An unsupported operation, missing capability, or external failure must block or pause without spending an implementation retry. An implementation failure may consume a bounded attempt. Provider exit only reports execution. Authenticated, exact candidate-bound gate results determine verification, and missing receipts or unresolved process state require reconciliation before a retry or acceptance decision.

Before a real recursive pilot, supply a separately isolated verifier for approved command and test gates. It must bind the exact candidate, gate definition, image and limits, mount only approved inputs, provide explicit scratch storage, block host credentials and uncontrolled network, and independently verify process cleanup before attaching evidence. Never execute generated code or tests through an unrestricted host gate. The generic adapter continues to support file gates only. This records handoff requirements and does not change AF04 acceptance criteria or implement its scheduler.

## Verification

The fixture checkpoint passed 24 focused Windows tests. Final locked Windows Python 3.12.13 regression passed with 280 dev+core tests in 291.18 seconds and 46 dev-only tests with 21 skipped. Ruff, plan validation, whitespace and protected-path comparison passed. The baseline compatibility test's exact current-revision expectation advanced from 1 to 2. Its legacy parser equality and graph checks remain in place. Earlier acceptance reports and AF00–AF02 specifications are unchanged. No live inference was invoked.
