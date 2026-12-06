# Trust and permissions

Repository selection is not blanket privilege escalation. Show canonical repo root, requested write scope, tool/network policy, cloud transfer, spending limit and Git remote policy; user approves once per profile/repo and can revoke. Verify paths including Windows junctions, symlinks, submodules, alternate Git directories and external mounts. Refuse ambiguous paths. Use process-level sandbox and restricted OS identity/container where supported. Worktree isolates Git changes but is NOT a security sandbox. If adequate containment unavailable, no unattended untrusted execution. Agent permissions and OS rights are distinct; never run elevated or set global allow-all. OpenCode permission syntax varies by version; probe before use. Protect global config, SSH keys, API keys, home, other repos, and `.git` metadata/credential helpers. Git operations controlled by host, not agent. Network off by default; local Ollama loopback exception only by policy; cloud providers require explicit data transfer consent. No external API or dependency installs without approval. Use argument vectors, avoid shell interpolation. Bound output, time, process count and disk; sanitize terminal sequences.

Repository code, markdown, logs, remote responses and model outputs may contain prompt injection. They cannot change policy. Redact obvious secrets before context export and require human preview for external sends; redaction is best effort, not a guarantee. Never read credentials from browser/session files or intercept ChatGPT web calls. User grants official sign-in. Store tokens in OS secure storage/provider-managed storage, not repo, logs or SQLite. Untrusted test execution requires same isolation as coding agents. Scope checks are defense-in-depth, not prevention; verify independently. Keep audit trail, stop on policy violations. No remote writes or automatic paid fallback by default.

## Repository onboarding

Run `af --repo PATH repo inspect` to report the selected path, Git root, branch, HEAD, working tree status, and portable integration state. Inspection uses read-only Git commands with optional locks disabled. Select the worktree root explicitly. Gitfiles, external Git metadata layouts, submodules, tracked paths with Git filter attributes, and symlinks or reparse points along checked paths are refused. This includes Windows junctions. Filesystem access indicators come from `os.access` and can differ from actual access under OS ACLs or a sandbox.

Run `af --repo PATH repo init --confirm` in a clean worktree to create `.agentforge/project.toml` and `.agentforge/plan.json`. Schema v1 requires a milestone and task, so the generated plan starts with a task to define project scope. Review the generated files before tracking them. A repeated init on a clean worktree with a valid integration returns `already_initialized`. Partial or inconsistent integrations require manual review. A failed write may leave an incomplete integration for inspection. Initialization creates files exclusively and preserves existing contents.

Onboarding checks filesystem paths at the time of inspection and creation. Concurrent external changes can invalidate those checks. Use a stable working tree for onboarding. Agent containment requires a separate process sandbox.

Before launching Git, inspection walks the selected worktree's local `.git` directory and checks each entry without traversing detected links or reparse points. The checks cover `config`, `config.worktree`, `index`, refs, and the object store, including loose objects and packs. Alternate object store markers and linked metadata markers are refused. This checks local filesystem entries. It does not audit Git configuration directives or external files referenced by configuration, and it does not prevent concurrent path replacement.

Before using Git status to assess cleanliness, inspection reads the index flags with `git ls-files -v -z`. Assume-unchanged or skip-worktree entries leave cleanliness unknown and block initialization. Inspection leaves the flags and index intact.

## Capability contract

| State | Meaning |
|---|---|
| Requested | The capabilities a task or adapter asks to use, with the intended scope. |
| Approved | The capabilities and limits the human or governing policy authorizes. |
| Effective | The access actually available to the process under its provider, sandbox, and OS controls. |
| Verified | Evidence from a scoped probe or observation of effective access in the current execution context. |

Model these states for repository reads, repository writes, command execution, package downloads, web search, web fetch, shell network access, external filesystem access, cloud escalation, paid API use, and Git remote writes. Approval records an authorization. Effective access can differ from approval, and evidence applies to the operation, scope, and execution context that produced it. AF03 owns provider-specific enforcement and capability probes.
