# AF00 public foundation

These are the implemented, UI-independent Python and CLI interfaces. [Runtime contracts](CONTRACTS.md) describe the future runtime. Compatible AF00 callers use the documented input types, return fields, and exit codes. Diagnostic wording, JSON formatting and key order, and undisclosed Python helpers are implementation details.

## Portable plan

| Interface | Inputs and results | Errors and side effects |
|---|---|---|
| `agentforge.plan.load_plan(path: Path) -> dict` | Reads UTF-8 JSON, validates it, and returns the decoded plan with its original fields and list ordering. | File access can raise `OSError`, malformed UTF-8 can raise `UnicodeDecodeError`, and malformed JSON can raise `json.JSONDecodeError`. Graph checks use the validator below. Reads only. |
| `agentforge.plan.validate_plan(plan: dict) -> list[str]` | Returns task IDs in dependency order. Each pass takes the current dependency-free tasks in sorted ID order, so task input order does not affect the result. | Raises `PlanError`, a `ValueError` subclass, for schema and graph violations it checks. Malformed field types outside the supported shape can raise `TypeError`. The function leaves the input intact and performs no I/O. |
| `agentforge.cli.project_plan(repo: Path) -> Path` | Resolves the selected directory and reads `.agentforge/project.toml` to locate the configured plan. Returns the existing resolved plan path inside that directory. | File access can raise `OSError`. Invalid TOML, unsupported configuration schema, escaped paths, missing keys or invalid field types can raise `ValueError`, `KeyError` or `TypeError`. Reads only. |

Schema v1 requires integer `schema_version = 1` and nonempty `milestones` and `tasks` lists. Milestone and task IDs are nonempty and unique within their respective lists. Each task references a known milestone and provides nonblank `title`, `objective`, and `spec` strings, nonempty string lists for `scope` and `acceptance`, and a `depends_on` list of unique task IDs. Dependencies must exist and be acyclic. The bootstrap does not validate the contents of referenced specs, enforce scopes, evaluate acceptance text, or validate `revision` semantics. Plan loading and validation convey no task readiness or acceptance.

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
