# Roadmap
AF00–AF04 are decomposed in milestones/ and portable plan. AF04 is the earliest recursive MVP; not the final product.

| Milestone | Target | Status |
|---|---|---|
| AF00 | Foundation and controlled repo onboarding | PLANNED |
| AF01 | Typed DAG, state, SQLite and progress | PLANNED |
| AF02 | Independent gates, snapshots and evidence | PLANNED |
| AF03 | Fake/OpenCode/Codex adapters, prompt builder, profiles | PLANNED |
| AF04 | Scheduler, escalation, resume, thin desktop GUI, self-host pilot | PLANNED |
| AF05 | Architect chat (manual + Ollama), context selection, proposal review | OUTLINE |
| AF06 | GitHub sync (fetch/pull/push), branch management, remote safety | OUTLINE |
| AF07 | Production Codex containment, subscription-only billing, operator consent, live verification and cloud escalation | OUTLINE |
| AF08 | Desktop polish, scheduling windows, packaging, diagnostics, self-upgrade | OUTLINE |

AF05+ are deliberately not in the runnable DAG until architect decomposes and human approves. The [AF07 specification](../milestones/AF07.md) carries production containment, enforceable subscription-only billing, operator consent, live Codex verification, and cloud escalation from AF03.03. Keep production Codex and cloud escalation disabled until independent verification. The local-first MVP proceeds through multiple approved local profiles and then human review. The self-host pilot can use a manually approved AF05 task or an independent fixture if AF05 isn't decomposed. AF04 can remain BLOCKED_EXTERNAL until real smoke is possible. Future AF should ingest QM's existing milestones with a small converter. No automatic import of arbitrary repo commands as trusted gates.
