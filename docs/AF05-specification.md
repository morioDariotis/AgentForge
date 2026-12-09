# AF05 autonomous development runner

The AF05 review branch provisionally depends on AF04.2-R01. The historical portable plan remains on revision 2. This specification describes a separate local development package and session, with separate runtime and evidence directories.

| Checkpoint | Responsibility |
| --- | --- |
| AF05.1 | Bounded directory package import and exact schema validation |
| AF05.2 | Durable authorization, source and toolchain binding, unchanged historical human decision semantics |
| AF05.3 | Serial orchestration of the existing Scheduler and authenticated intermediate verification |
| AF05.4 | Policy-derived repair and local model escalation with deterministic stop classification |
| AF05.5 | Protected preparation inputs, cumulative frontier, cancellation and ownership-sensitive recovery |
| AF05.6 | Independent cumulative gates, local result branch, patch and reports |
| AF05.7 | Operator CLI, controlled end-to-end gates and separate live acceptance instructions |

Version 1 restricts the plan to a linear chain and local Docker-based workers with approved loopback Ollama identities. The trusted controller prepares a separate repository from the bounded source Git tree. It records the original source commit and tree, the equivalent staging source commit, and the fixture preparation commit. This preserves byte and mode identity while keeping staging Git history separate from the original repository. The task plan and evidence use the preparation commit. The provider receives only the current projection and approved bounded prompt.

One human authorization establishes the deadline and immutable inputs. Task approval, repair and attempt decisions refer to that authorization. Existing runtime task acceptance remains the dependency mechanism, with explicitly typed machine-verification provenance for AF05. Final human product acceptance is a separate decision and is outside the runner.

The scheduler and existing AF02 evidence readers remain authoritative. Session records are authenticated cursors and report references. The initial infrastructure policy stops at external errors or uncertainty. Recovery uses existing ownership and process observations and may require operator reconciliation before continuing.

## Result semantics

- **SUCCESS** means every required task was machine-verified and every approved cumulative gate passed on that exact tree. The result branch records a new commit with that same tree and a direct parent at the preparation snapshot. Failed-attempt commits remain in diagnostic history.
- **PARTIAL_SUCCESS** means a later task stopped with a settled process and an earlier cumulative task frontier was verified. The partial result ref and patch use only that frontier. They carry no cumulative regression claim.
- **BLOCKED** means a policy check, external dependency, exhausted implementation retry budget, or cumulative gate prevents success. A failing cumulative gate does not create a result branch.
- **CANCELLED** means cancellation was observed without unresolved process ownership.
- **INTERRUPTED** means an operation was interrupted or cleanup or verification ownership still requires reconciliation. An interrupted final verification never starts a duplicate invocation merely because a completion record is missing.
- **BUDGET_EXHAUSTED** means the deadline passed or the remaining budget could not admit the next authorized operation. Bounded emergency cleanup can finish after the deadline.

The staging repository contains the local result and candidate refs. The source-to-result patch is based on the verified equivalent source tree, so it includes the reviewed preparation files. The report lists them separately from application changes. No source branch integration or remote write occurs.
