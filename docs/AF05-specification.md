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
