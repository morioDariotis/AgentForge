# AF03 generic local execution handoff

Base `5ed8a0e60a3739d26cac5f0829e2c262a1392c48`. Accepted master `e221ac075e45680b67a9970ae8fb086d641a69cc`. The [original authenticated desktop fixture PASS](AF03-closure-audit.md) remains a separate regression fixture. This checkpoint does not record acceptance.

## Implementation and boundaries

- [Docker adapter](../../src/agentforge/docker_adapter.py) implements the existing `Adapter.run` contract as a trusted orchestration wrapper. It consults the active AF02 runtime, including project, approved task, attempt version and accepted dependency events, verifies the clean exact Git candidate and composition, and checks the prompt binding. Preview binds request, approved gate definitions, host implementation digest, scoped seed, deletion authorization, image, toolchain, exact local identity, limits and expiry. A persistent consumption marker prevents replay. The per-worktree writer marker prevents a subsequent generic launch until completion or explicit reconciliation.
- The caller grants exact file access, plus the literal Ollama loopback endpoint. The adapter rejects paid budgets it cannot enforce and capabilities beyond file projection and the host relay. Scope prefixes remain an upper bound and never cause a directory to be copied wholesale. Candidate entries must be tracked, non-executable regular files to be projected. Existing writable files require explicit read approval. Deletions require an additional concrete list in the preview. Dot paths, sensitive names, OpenCode project configuration and AF02-protected paths are excluded. Explicit read approval is still required for the contents of every projected file.
- [DockerBackend](../../src/agentforge/docker_backend.py), [transport](../../src/agentforge/local_transport.py), [container helper](../../deploy/generic_workspace.py) and [bundle validator](../../src/agentforge/workspace_bundle.py) seed the owned tmpfs-backed volume over attached stdin. The original workspace probe runs before the writer, including a generic helper readability check. The container keeps the existing non-root, read-only-root, quota, PID, CPU, memory, dropped-capability, and network-disabled configuration. The host relay remains the only inference path. Host paths, Git metadata and unrelated files are not mounted. OpenCode permissions restrict tool edits to the exact approved names. A host-side stopped export comparison independently enforces the scope even if a process changes another projected file.
- The workspace helper reads a bounded file representation rather than extracting archives on the host. It rejects links, special files, unexpected modes and oversized trees. The host rejects ambiguous paths, file/directory and case collisions, properties outside the bundle schema, unexpected file changes, and unauthorized deletions. The bundle is bound to the owned invocation and approved snapshot through its lifecycle and seed digest. Host mutations begin only after confirmed writer removal and full validation. Existing AF02 checkpoint, composition, and evidence attachment code owns the update. Only independently approved file gates are enabled on this first generic boundary, so generated code and tests are never invoked by an unrestricted host gate. Export or checkpoint failures leave explicit diagnostics. Verification PASS or FAIL is read from the AF02 receipts, and no acceptance is recorded.

The initial supported boundary is a bounded projection of up to 128 exact files with portable ASCII names, 128 KiB per file, and a 512 KiB serialized seed/export limit. It does not import unapproved context, executable files, arbitrary repository trees, or shell tools. The desktop image must be rebuilt because the generic helper is new. Neither a Docker worktree nor the model's success claim supplies independent acceptance evidence.

## Controlled end-to-end fixture

[The generic fixture](../../src/agentforge/generic_smoke.py) starts from a nonempty committed tree. It modifies an existing note, creates another file and deletes one explicitly approved obsolete file while keeping the protected project file outside the container projection. [Behavioral tests](../../tests/test_generic_docker_adapter.py) call the real `DockerAdapter.run` and use a controlled Docker backend. The trusted host creates a real Git checkpoint and attaches all three AF02 receipts. The tests also exercise gate FAIL, protected and out-of-scope exports, disallowed deletion, oversized and malicious bundles, scope and composition mismatch, replay, model error, cancellation and uncertain process state. Existing Docker transport and lifecycle tests remain in the full regression.

## Desktop workflow

The architect approved a separate live preservation fixture. The controlled deletion fixture remains in the regression suite. Live deletion remains unsupported for the verified Qwen/OpenCode tool catalog and is blocked before inference. [Capability evidence](AF03-provider-capability.md).

Use the reviewed implementation and the existing locked `.venv-operator`. Rebuild from the previously verified cache to include the new helper. This stage uses offline config verification and makes no inference request.

```powershell
$env:UV_PROJECT_ENVIRONMENT = Join-Path $PWD '.venv-operator'
$afState = Join-Path $env:LOCALAPPDATA 'AgentForge/AF03LocalSmoke'
$afDocker = (Get-Command docker.exe -CommandType Application).Source
$afArgs = @('--docker', $afDocker, '--state', $afState)
$afBuild = @(& .\scripts\provision-af03-pinned.ps1 -RebuildFromCache -ConfirmAction)
if ($LASTEXITCODE -ne 0) { throw 'AF03 offline image build failed' }
$afImage = $afBuild[-1]
uv run --locked --no-sync python -I -m agentforge.generic_smoke Preflight @afArgs --image $afImage
if ($LASTEXITCODE -ne 0) { throw 'Generic Docker preflight failed' }
$afPreview = (uv run --locked --no-sync python -I -m agentforge.generic_smoke Prepare @afArgs --image $afImage --model 'qwen3.5:9b' | Out-String)
if ($LASTEXITCODE -ne 0) { throw 'Generic preview failed' }
$afPreview
```

Review the synthetic scope, prompt, file grants, empty deletion list, toolchain, model identity and limits. Only `work/note.txt` and `work/added.txt` are writable. The obsolete file is projected for reading and protected `AGENTS.md` stays outside the container. Execution requires separate approval for this exact nonempty local-model attempt. Enter the digest from the approved preview when authorized.

```powershell
$afRequest = $afPreview | ConvertFrom-Json
$afApproval = Read-Host 'Enter the approved exact digest'
uv run --locked --no-sync python -I -m agentforge.generic_smoke Execute @afArgs --fixture-id $afRequest.fixture_id --approval $afApproval
```

Expected output includes the run ID, a completed EXITED observation, AF02 receipt references, and PASS for the independent `note`, `addition`, `preservation`, and `protected` gates. A failed gate does not authorize acceptance. To inspect the lifecycle and transport diagnostics:

```powershell
$afRunId = $afRequest.preview.approval.run_id
$afWorkspace = Get-Content -Raw -LiteralPath (Join-Path $afState "$afRunId/workspace.json") | ConvertFrom-Json
$afWorkspace
Get-Content -Raw -LiteralPath (Join-Path $afState "$($afWorkspace.writer)/lifecycle.json")
Get-Content -Raw -LiteralPath (Join-Path $afState "$($afWorkspace.writer)/execution.json")
```

After the original caller stops, reconcile owned Docker resources using the run ID from the preview:

```powershell
uv run --locked --no-sync python -I -m agentforge.generic_smoke Recover @afArgs --run-id $afRequest.preview.approval.run_id
```

Docker recovery alone does not clear an unresolved inference or host writer marker. Preserve the marker, consumed approval and worktree for an explicit trusted reconciliation when ownership, cleanup or verification is uncertain. Use a new attempt and approval after reconciliation. No approval in this report authorizes inference.

## Remaining acceptance blockers

The generic Docker image, materialization, worker, export and AF02 receipt still need one separately approved desktop run. The existing PASS covers the original synthetic fixture only. Production Codex remains disabled. Its verification and escalation requirements are deferred to AF07 under [approved plan revision 2](AF03-plan-revision-2.md). Do not start AF04 or accept AF03 until the remaining AF03 requirements are independently verified.

## Locked Windows verification

The final Python 3.12.13 run used the existing locked environments, the local dependency cache and cleared PYTHONPATH. Dev+core passed 273 tests in 229.32 seconds. Dev-only passed 46 with 20 skipped in 8.48 seconds. Ruff, PowerShell syntax, whitespace and protected-path comparison passed. The earlier installed doctor, plan validation and deterministic fake smoke passed. The generic fixture's controlled tests exercised the actual adapter, Git checkpoint and AF02 gate attachment. Desktop Docker validation of the new helper and live generic inference remain pending.
