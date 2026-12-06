# Runtime contracts (normative target; AF01–AF04 implement)

This document defines future runtime behavior. The implemented bootstrap and typed portable interfaces are documented separately. [Public foundation](FOUNDATION.md)

## Plan and revisions
Portable plan schema v1: project config points to JSON with schema_version, revision, milestones, tasks. Task stable id, milestone, title, objective, dependencies, scope, spec, acceptance. AF01 adds structured gates, readiness metadata, required flags and validates schema migrations; don't silently change v1 semantics. A planned task with natural-language acceptance isn't automatically runnable: human approves exact scope and machine gates first. Proposal: id, base_revision, base_commit, rationale, operations, risk, changed dependencies/gates, affected tasks. Validate graph and compare revision before apply; transactional, append audit event; changing accepted task invalidates its evidence and dependent acceptance or requires explicit review.

## State machine
Task: PLANNED -> READY -> RUNNING -> VERIFYING -> ACCEPTED. RUNNING/VERIFYING -> RETRY_PENDING -> READY; exhaustion -> BLOCKED; human gate -> REVIEW_REQUIRED -> ACCEPTED or RETRY_PENDING; cancel -> CANCELLED, interrupted -> INTERRUPTED. Explicit human resume only from blocked/cancelled/interrupted after reconciliation. ACCEPTED -> STALE when plan/gate or accepted snapshot changes incompatibly. No ACCEPTED without all required gate results PASS and satisfied dependencies. Run states and attempt states separate from task state. Attempt status: STARTED, EXITED, TIMEOUT, CANCELLED, INTERRUPTED, INFRA_ERROR. Gate result: PASS, FAIL, ERROR, TIMEOUT, REVIEW_REQUIRED, SKIPPED (never accepted for required gate). Store revisions and Git base/snapshot with every decision. Startup reconciles orphaned attempts; no blind rerun of an unknown process.

Readiness: DRAFT / SPECIFIED / APPROVED (decomposition separate from execution). Execution progress = accepted required tasks / required tasks at current revision; decomposition = approved task specs / planned tasks; unknown scope shows unknown, not 100%. Milestone PASS requires required tasks accepted + milestone gate + independent review; empty milestone not PASS. Downstream dependencies refer to accepted immutable revisions. Display counts and numerator/denominator.

## Candidate and acceptance

A candidate snapshot identifies the exact proposed content by an immutable Git commit SHA. Implementation completion means the candidate and its evidence are available for verification and independent review. An accepted checkpoint is the baseline promoted by an explicit orchestrator decision after the required gates pass and dependencies are satisfied.

Bind acceptance to the reviewed candidate SHA, the base checkpoint SHA, approved plan revision, and required gate definitions and evidence. Record the gate revision or configuration digest, each evidence reference or digest, reviewer identity, and decision. A report-only acceptance commit can record that decision and become the new baseline after integration. The record still identifies the original reviewed candidate. A change to reviewed implementation, applicable plan revision, or gate evidence requires reconciliation and renewed review of affected findings before promotion.

Execution requires at least one explicitly defined required gate. Acceptance requires passing evidence for every required gate, including any required manual gate. Natural-language acceptance remains descriptive. Bind attempts to the exact accepted dependency candidates and acceptance events used at start. Candidate completion, task gate evidence, and acceptance must use that binding. Invalidation propagates to transitive dependents. Reconcile affected running attempts before invalidating their prerequisites.

The current manual GitHub workflow starts a dedicated `review/<task-id>` branch from accepted `master`. A scoped candidate commit goes to the review branch. Independent review checks the candidate SHA and its evidence. After explicit acceptance, the orchestrator records the decision, fast-forwards `master` to the accepted history, and verifies the remote checkpoint. If `master` has diverged, stop and reconcile with the orchestrator. AF00 uses operator-driven Git for these steps. Future automated Git integration follows the consent rules below.

## Execution and blocking

| Record | Purpose |
|---|---|
| Task execution state | Lifecycle and transition eligibility for the approved task revision. |
| Attempt outcome | What happened during one execution, including exit, interruption or infrastructure failure. |
| Gate outcome | Result of an individual verification command or manual gate against a snapshot. |
| Blocking reason | Why progress is paused, what evidence supports the pause, and the condition required to resume. |

| Classification | Handling |
|---|---|
| Implementation failure | Record a defect attributed to the candidate. A scoped repair can use the implementation repair budget. |
| Verification failure | Record the gate and evidence. Diagnose whether the candidate failed an assertion, the gate could not run, or the evidence is invalid before authorizing a repair. |
| External blocker | Record the missing dependency, service, or effective access and the condition for retry. Required gates remain non-PASS while blocked. |
| Permission request | Record the operation, scope, and reason for approval. Pause dependent work until the decision arrives. Recheck effective access before proceeding. |

External blockers and pending or denied permission requests do not automatically consume the implementation repair budget or trigger model escalation. Keep the candidate and its evidence traceable while the external condition or approval is resolved.

## Capabilities

Requested capabilities describe the task's intended operations and scope. Approved capabilities record the human or policy authorization and its limits. Effective capabilities describe what the current execution context actually allows. Verified capabilities attach scoped evidence about effective access in that context. A successful probe is evidence of access and grants no authorization. Provider-specific checks belong to AF03. [Capability contract](SECURITY.md#capability-contract)

## Agent and gate interfaces
AgentRequest: run_id, attempt_id, task snapshot, worktree path, base_sha, approved scope, prompt, provider/profile, timeout, context_manifest, consent flags, limits. AgentEvent: seq, timestamp, kind, bounded/redacted payload. AgentResult: outcome, exit_code, stdout/stderr artifact refs, usage (unknown allowed), changed paths, duration; no authoritative PASS field. Async Adapter: probe, run(request, event_sink, cancel_token), cancel; kill process tree where supported. GateSpec: id/type/required, trusted argv, cwd relative, timeout, expected, scope, revision. GateResult: outcome, command, exit, timestamps, base/snapshot SHA, config hash, artifact hash/ref, reviewer identity for manual checks. Store raw evidence with access controls; redact exports. Gate engine runs separately from agent process; protect gate definitions, baseline tests and verifier from tampering. Tests executed in sandbox can themselves be malicious; never run unknown tests with unrestricted host privileges.

## Scheduler
Stable topological priority (priority then id); one write lock per canonical repo. Before run: approved plan, deps, clean base, verified policy, available budget and consent. Lock, create worktree, checkpoint, build prompt, execute, inspect diff/scope, run gates, record decision transactionally. The trusted orchestrator records the candidate and keeps it isolated until explicit acceptance and integration approval. Classify failures and permission pauses using the execution and blocking contract before retry or escalation. Invalid spec, security violation, or dirty repo requires a block and human review. Keep failed attempts and artifacts; repairs may carry last diff only with explicit policy and scope checks, otherwise clean checkpoint. No unlimited loop. Costs unknown are not zero; paid providers require cap and preflight; actual usage reconciled. No silent downgrade of sandbox, cloud consent, or billing mode. Cancellation terminates process tree and marks unfinished gates non-PASS. If restart cannot prove process is dead, block.

## Git sync (AF05+)
Git CLI using user-approved remote and existing credential helper/SSH or gh auth. Fetch is explicit/approved and does not change checkout; pull ff-only on clean selected branch, conflicts BLOCKED; push explicit preview of remote/branch/commits, no force and no automatic push to default branch. Remote URL changes require new consent. Authentication failure surfaced; never log tokens. Tests with local bare repo simulate push/pull. No dependency on ChatGPT's GitHub connector for local desktop access.
