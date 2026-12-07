# AF00 public foundation

These are the implemented, UI-independent Python and CLI interfaces. [Runtime contracts](CONTRACTS.md) describe the future runtime. Compatible AF00 callers use the documented input types, return fields, and exit codes. Diagnostic wording, JSON formatting and key order, and undisclosed Python helpers are implementation details.

## Portable plan

| Interface | Inputs and results | Errors and side effects |
|---|---|---|
| `agentforge.plan.load_plan(path: Path) -> dict` | Reads UTF-8 JSON, validates it, and returns the decoded plan with its original fields and list ordering. | File access can raise `OSError`, malformed UTF-8 can raise `UnicodeDecodeError`, and malformed JSON can raise `json.JSONDecodeError`. Graph checks use the validator below. Reads only. |
| `agentforge.plan.validate_plan(plan: dict) -> list[str]` | Returns task IDs in dependency order. Each pass takes the current dependency-free tasks in sorted ID order, so task input order does not affect the result. | Raises `PlanError`, a `ValueError` subclass, for schema and graph violations it checks. Malformed field types outside the supported shape can raise `TypeError`. The function leaves the input intact and performs no I/O. |
| `agentforge.cli.project_plan(repo: Path) -> Path` | Resolves the selected directory and reads `.agentforge/project.toml` to locate the configured plan. Returns the existing resolved plan path inside that directory. | File access can raise `OSError`. Invalid TOML, unsupported configuration schema, escaped paths, missing keys or invalid field types can raise `ValueError`, `KeyError` or `TypeError`. Reads only. |

Schema v1 requires integer `schema_version = 1` and nonempty `milestones` and `tasks` lists. Milestone and task IDs are nonempty and unique within their respective lists. Each task references a known milestone and provides nonblank `title`, `objective`, and `spec` strings, nonempty string lists for `scope` and `acceptance`, and a `depends_on` list of unique task IDs. Dependencies must exist and be acyclic. The bootstrap does not validate the contents of referenced specs, enforce scopes, evaluate acceptance text, or validate `revision` semantics. Plan loading and validation convey no task readiness or acceptance.

## Typed portable documents

The `core` extra adds `agentforge.portable`. The bootstrap interfaces above and the existing CLI still use the standard-library validator. The typed layer also uses the bootstrap's graph validation and dependency ordering.

| Interface | Contract |
|---|---|
| `ProjectConfig.model_validate(mapping)` | Validates the portable configuration, including a project ID, relative plan path, optional instructions path, and optional typed policy. Use `tomllib` to read the existing TOML. |
| `PortablePlan.model_validate(mapping)` | Validates a revisioned plan of `Milestone` and `Task` records. `dependency_order()` returns the same dependency layers and ID order as the bootstrap. |
| `ProjectConfig.from_json(text)`, `PortablePlan.from_json(text)` | Decode JSON text and validate it. Invalid documents raise `ValueError` or a Pydantic `ValidationError`. The strict JSON entry point rejects duplicate object keys and nonfinite numbers. |
| `document.to_json()` | Revalidates the current data and exports deterministic JSON with sorted object keys, original array order, and typed defaults included. The export leaves the source intact. |
| `ProjectConfig.model_json_schema()`, `PortablePlan.model_json_schema()` | Return JSON Schema mappings for the supported shapes. Graph checks, lexical path checks, gate cross-field rules, and duplicate JSON key checks also run in Python. |
| `PlanSnapshot(plan)` | Stores the plan's validated JSON as immutable text. `to_json()` returns that text and `to_plan()` creates a fresh mutable typed view each time. Changes to the original plan or a view leave the snapshot intact. |

Both typed documents require integer schema version 1. Plans require a positive integer revision. Identifiers are nonempty strings without whitespace. Unknown structural keys are rejected, including runtime execution state. Each typed record supports an explicit `extensions` map for named JSON data. Nested JSON data is preserved, and array ordering remains significant. Editable model instances can carry nested edits until revalidation at export or snapshot creation.

Milestone decomposition and acceptance text retain their original meaning. Task metadata can declare `required` (default true), `readiness` (`DRAFT`, `SPECIFIED`, or `APPROVED`), and structured `gates` (default empty). Gate declarations have a unique ID per task and may describe command, file, diff, or manual verification. Command declarations require an argument vector. Authored readiness, gate declarations, and natural-language acceptance do not grant approval or execute anything. Existing schema-v1 plans may omit the metadata and need no migration.

## Repository onboarding

| Interface | Inputs and results | Errors and side effects |
|---|---|---|
| `agentforge.repository.inspect_repository(path: Path) -> RepositoryInspection` | Takes the selected Git worktree root. Returns the report below, including partial observations when inspection stops. | Expected path, filesystem, and Git failures are reported in `error`. Read-only filesystem observations and local Git commands with optional locks disabled. |
| `agentforge.repository.initialize_repository(path: Path, *, confirmed: bool = False) -> str` | Requires explicit confirmation and a clean, supported worktree. Returns `initialized` when it creates `.agentforge/project.toml` and `.agentforge/plan.json`, or `already_initialized` for a clean valid integration. | A refusal raises `RepositoryError`, a `ValueError` subclass. Filesystem failures may raise `OSError`. Creates files exclusively, preserves existing contents, and can leave an incomplete integration if a write fails. Performs no staging, commit, remote operation, or agent execution. |

### Repository inspection result

| Field | Meaning |
|---|---|
| `selected_path` | Absolute selection, canonical once path validation succeeds. |
| `git_root` | Discovered worktree root, detected enclosing root rejected as a selection, or `None` if unavailable. |
| `valid` | Git confirmed the selected directory as its worktree root. Later inspection can still fail, so also check `error`. |
| `head`, `branch`, `head_state` | Commit SHA and branch name where available. State is `attached`, `detached`, `unborn`, or `None` if unconfirmed. Detached HEAD has no branch name. Unborn HEAD has a branch name and no commit SHA. |
| `dirty` | `True` for changes reported by Git status, `False` for a clean status after prerequisite checks, or `None` if cleanliness could not be established. |
| `integration` | `absent`, `incomplete`, `invalid`, `valid`, or `unknown` when inspection did not establish the integration state. Integration validity covers the portable files and plan validation. |
| `access` | Advisory `root_read`, `root_write`, and `root_search` booleans from `os.access`, or an empty mapping when these checks did not run. |
| `unsafe`, `error` | `unsafe` flags a recognized unsafe or unsupported condition. `error` is a diagnostic or `None`. Ordinary Git or filesystem errors can set `error` while `unsafe` remains false. |

Python callers see `None` and CLI JSON shows `null`. For path and metadata checks, flag handling, and their limits, see [Repository onboarding](SECURITY.md#repository-onboarding).

## Command line

`af` and `python -m agentforge` use the same command parser. Place the optional global `--repo PATH` before the command. The default is the current directory. Global `--help` and `--version` exit 0. Argument parsing errors exit 2 with a diagnostic on stderr.

| Command | Output and exit |
|---|---|
| `af doctor` | JSON on stdout with application version, Python version and support, PATH results for Git, uv, OpenCode, Codex, Ollama and GitHub CLI, and `BOOTSTRAP_READ_ONLY` mode. Exits 0 on Python 3.12 or newer, otherwise 1 if it runs. A null executable means it was not found on PATH. The command performs discovery only. |
| `af [--repo PATH] validate` | Reads the configured plan and prints validated milestone and task counts on stdout. Exits 0 on success or 2 on a handled error. |
| `af [--repo PATH] plan` | Prints tasks in dependency order, with their titles, dependencies and the bootstrap label `PLANNED`. Exits 0 on success or 2 on a handled error. |
| `af [--repo PATH] repo inspect` | Writes the inspection report as JSON to stdout. Exits 2 when `error` is set and 0 otherwise. A dirty result or an incomplete integration can still be a successful inspection. |
| `af [--repo PATH] repo init --confirm` | Returns JSON with `result` set to `initialized` or `already_initialized`, exit 0. Missing confirmation, refusal or a handled write error exits 2 with a diagnostic on stderr. |

`validate` and `plan` resolve `.agentforge/project.toml` and its configured plan path within the selected directory. These read commands check resolved path containment and do not require a Git checkout. They do not perform repository onboarding or change execution state. Handled operational errors use stderr except for the structured `repo inspect` report.

## Local runtime

The following commands require the optional `core` extra and emit JSON. Bootstrap commands remain available with the `dev` extra alone. The runtime belongs to the project identity and canonical repository root. It stores its data in `.agentforge/runtime/runtime.sqlite`.

| Command | Behavior |
|---|---|
| `af runtime init --confirm [--plan FILE]` | Creates the runtime from the configured portable plan or imports an explicit typed plan into the new database. Requires a valid Git root and committed HEAD. |
| `af status` | Shows the active runtime revision, task readiness, and milestone counts and reasons. |
| `af next` | Shows the first eligible task in deterministic dependency order, or null. |
| `af plan --runtime` | Shows the active plan and actual execution eligibility. |
| `af plan import FILE` | Reads and validates the typed plan and reports its revision and counts. Use initialization or an approved proposal to persist it. |
| `af plan export [--out FILE]` | Exports the current SQLite plan snapshot to stdout or an explicitly named new file. |
| `af proposal preview FILE` | Validates the proposal and its base against the active plan and repository HEAD. Includes the proposed plan, task and milestone change summaries, and a digest. |
| `af proposal apply FILE --confirm --digest SHA256 --reviewer NAME --evidence REF` | Revalidates the confirmed digest and active base, applies exactly the next plan revision in SQLite, and records the proposal and reviewer decision. |

Use the global `--repo PATH` before the command to select the worktree root. A proposal JSON object contains `id`, `base_revision`, `baseline_sha`, and the complete revised typed `plan`. Proposal edits cover portable plan data. Project configuration and policy are outside that surface. A proposal conflicts if its revision or baseline differs from the active snapshot, or repository HEAD differs from the runtime baseline. Keep Git stable during application because the HEAD observation and SQLite transaction are separate. The CLI identifies the operator through the supplied review record and relies on OS access controls for the local trust boundary.

Read-only commands leave the database and portable files untouched. Proposal application commits only SQLite state and its audit event. Export reads a committed snapshot separately and creates a new file without overwriting existing files or targeting the configured portable plan. If export is interrupted, the SQLite snapshot can be exported again to a new path. There is no cross-resource transaction.

Trusted local callers can use `agentforge.runtime.RuntimeStore` to record task approvals, attempt outcomes, gate evidence, and acceptance decisions. They can reconstruct state from the ordered event stream and query readiness and progress with `agentforge.readiness`. The runtime persists these observations and does not execute gates or reconcile live processes.

A portable task without a required structured gate remains valid and reports `required_gate_missing` in runtime readiness. A human-only task can declare a required manual gate. The operator must supply passing evidence for every required gate before accepting the task.

Starting an attempt records its event sequence and the exact candidate and acceptance event for each prerequisite. Pass that start sequence as `attempt_version` when reporting completion, recording task gate evidence, or accepting the candidate. A replacement acceptance event changes the dependency binding even when the candidate SHA stays the same. Invalidation clears affected dependent candidates and evidence transitively. If an affected attempt is running, the operator must first record its actual completion, cancellation, or reconciliation. Invalidated candidates and evidence remain in the audit history. After prerequisites are accepted again, a stale task can become eligible for a new attempt.

The SQLite table schema stays at version 1. New event fields are additive. Legacy task verification and acceptance records without attempt bindings replay as stale in the active view, while their original events remain readable. Legacy milestone evidence without a binding sequence requires fresh evidence. A legacy running attempt can still report a non-candidate outcome with `attempt_version=None`. Once new records are written, use the updated runtime reader.

## Independent gates

`agentforge.gate_spec` defines trusted gates and policies. A command policy approves an absolute executable and its digest, exact arguments, a candidate-relative working directory, and resource limits. A file gate checks a bounded SHA-256 or absence under a verified parent. A diff gate checks the complete baseline-to-candidate path set against approved prefixes. A manual gate starts pending review. Portable declarations remain descriptive.

`agentforge.worktree.Worktrees` manages candidate branches under a trusted external registry. A checkpoint verifies changes, stages them in the owned worktree, and commits the exact scoped tree using a compare-and-swap branch update. Protected paths require a separate authorization for the exact tree and paths. Git attribute changes remain prohibited. Confirmed cleanup removes clean owned worktrees and preserves their branches.

`agentforge.acceptance.AcceptanceService` links the exact worktree candidate, approved definitions, execution policy, authenticated receipts and AF01 attempt bindings. The review ticket binds the current set of gate results, including the milestone's task acceptance events. Manual decisions and final acceptance are separate actions. Run this API in the trusted orchestration process. Evidence manifests use a private verifier key that must be kept separate from artifacts, and the trusted store verifies artifact digests when reading results.

The local executor supports explicitly trusted commands and controlled fixtures. It bounds capture, uses a controlled environment and records interruption as non-PASS. It can attempt direct process termination. Process-tree termination and provider containment require separate verification. The operator must reconcile interrupted verification before retrying. Redaction covers common secret patterns and does not guarantee the removal of all encoded or unfamiliar secrets.

Verification checks the stage-zero index against the immutable commit tree and hashes the actual tracked bytes independently of Git's stat cache. On POSIX it also checks the executable bit. On Windows the executable mode is checked through the index and tree. The supported checkout conversion is uniform CRLF under the effective Git text and line-ending rules, bounded to 16 MiB per converted file. The verifier checks the normalized bytes using Git's built-in conversion and rejects filters, ident expansion, working-tree encodings, and unsupported attribute settings. Candidate observation is repeated across gate execution and at acceptance.

Before any command gate can launch, the runtime appends an in-flight verification event. It also clears the prior gate result. Completion attaches evidence and resolves that event in one SQLite transaction when process handling is conclusive. A signed result can carry uncertain process state even when its verdict changes after a snapshot check. Lost attachments and optimistic conflicts leave the event open on reopen. Acceptance, new verification, invalidation and plan revision are blocked until a trusted operator has reconciled the process and records the decision with `AcceptanceService.reconcile`. This uses additive event fields under SQLite schema version 1. Earlier events remain readable. Use the updated reader after writing the new records.

Task gate evidence binds the exact prerequisite acceptance events and a verified Git composition digest. Each prerequisite's accepted candidate must be an ancestor of the task candidate. Task scope applies to the change from the inherited dependency tree. Conflicting divergent prerequisite changes are refused. Protected paths are checked across the cumulative baseline diff under the same exact-tree exception rules. A milestone checks the integrated history against its accepted task candidates and its own approved regression gates. Squash and cherry-pick equivalence proofs are outside AF02. Ancestry does not detect semantic regressions, so the integrated gates still run on the exact candidate.

## Agent diagnostics and task context

The optional core extra adds the agent interface, OpenCode and Codex adapters, and a deterministic fake. The request binds the task, plan revision, baseline, candidate, dependency acceptance events, attempt, owned worktree, scope and exact prompt digest. An adapter returns observations. Independent AF02 acceptance remains a separate operation.

| Command | Behavior |
|---|---|
| `af agents doctor [--allow-ollama] [--ollama-endpoint URL] [--codex-home PATH]` | Inspects installed CLI help and versions. Explicit options permit a loopback model inventory or provider-managed login check. Neither launches inference. |
| `af agents list [--config FILE]` | Lists local profiles and ordered chains. The existing illustrative TOML is the default. Legacy direct Ollama architect entries are identified as unsupported direct chat profiles. |
| `af agents preflight --profile ID [--config FILE]` | Reports model, permission, consent, authentication or budget readiness. Accepts the same discovery options as doctor. Exit 3 means the profile is blocked. |
| `af agents smoke --provider PROVIDER --confirm` | Runs the fake end-to-end demonstration in a disposable repository. Real providers return exit 3 until a trusted host supplies verified containment and any required consent. |

Use an untracked or external file for personal profiles. The TOML profile describes configuration, and listed approvals are claims until the trusted orchestrator verifies them. AF03 selects a profile purely by ordered implementation-failure history and does not advance on permission or availability blockers. Hard monetary budgets fail closed where reliable cost enforcement is unavailable.

The trusted launcher must verify effective file and network access, protected boundaries and process lifecycle for the exact invocation. OpenCode requires isolated data and configuration roots and exact Ollama loopback egress. Codex requires a provider-managed ChatGPT identity, independently verified subscription-only billing, explicit cloud consent and a read-only or owned-worktree sandbox. Unsupported commands, missing proofs or absent consent prevent a launch. POSIX process groups and Windows direct termination are cleanup mechanisms, and process-tree uncertainty remains a distinct result.

The prompt builder emits four task modes and a digest over exact UTF-8 bytes. Excerpts and authenticated diagnostics remain untrusted context, with explicit provenance and truncation. No complete repository export is performed by default. Keep the durable in-flight record and outcome attachment on the trusted orchestration side of the process boundary.
