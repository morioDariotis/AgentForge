# AF03 local provider closure

Starting checkpoint `4f833859e1dba66af0027c3655cedc21e229ebe8`. Accepted master `e221ac075e45680b67a9970ae8fb086d641a69cc`.

- [x] Supervise the attached transport and reconcile the owned container. Subprocess tests cover deadlines and malformed frames. Timeout and unresolved inference remain in lifecycle records.
- [x] Implement digest-pinned Linux provisioning and explicit local-provider configuration.
- [x] Bind model identity, enforce attempt budgets, and cover truncated responses. The trusted Ollama daemon exposes a mutable tag with no atomic compare-and-infer operation, so the host rechecks identity before each inference request.
- [x] Prepare exact disposable requests and consume approvals durably.
- [x] Export the stopped workspace and verify it through AF02. Modeled tests cover writer removal, read-only export, gate PASS and FAIL, and out-of-scope bytes.
- [x] Add desktop containment probes and exercise the workflow with synthetic inputs.
- [x] Deliver the desktop PowerShell workflow and evidence commands.
- [ ] Complete real desktop provisioning, authorized containment probes and the first local coding smoke.

Locked Windows CPython 3.12.13 gates passed with cleared PYTHONPATH. Dev+core passed 226 tests in 176.72 seconds before the final recovery regression was added. The final focused run covered the recovery change and passed 21 tests in 8.17 seconds. Dev-only passed 34 tests with 18 skipped. Ruff, doctor, validation, fake integration, PowerShell syntax and protected-path comparison passed. No provider inference ran. Status remains IMPLEMENTATION_INCOMPLETE, with the checkpoints kept local until the execution workflow is complete.

## Desktop workflow implementation

Live verification remains pending. Earlier evidence below describes its exact previously tested checkpoints.

| Component | Evidence and remaining verification |
|---|---|
| Workspace handoff | The attempt owns a labeled 8 MiB tmpfs-backed Docker named volume. A trusted holder pins its lifetime across writer removal. The writer, probe, holder, and exporter have individually tracked identities. Docker cleanup must confirm writer removal before a network-disabled, read-only helper can export. The helper accepts only one regular, non-executable, single-link file. AF02 validates the bounded archive independently and persists the candidate and gate receipt before the holder and volume are removed. Tests model Docker state transitions. Docker Desktop must verify the actual tmpfs lifetime, quota, mount flags and launch behavior. |
| Toolchain | Provision takes an approved digest-pinned Python base and an exact version and checksum for a standalone Linux OpenCode binary. The build checks the executable SHA256 and required CLI flags offline. The runner configures only the explicit local model and keeps provider events off the duplex stream. The operator must build the approved inputs and exercise Linux OpenCode's actual runtime. [OpenCode installation](https://opencode.ai/docs/) · [Custom model configuration](https://opencode.ai/docs/models/#compatible) |
| Approval | Prepare creates an empty committed synthetic fixture and emits the complete request and approval digest. Execute checks the baseline, context, code policy, toolchain, local model identity and expiry and consumes the approval before launch. The prompt contains synthetic Python code only. |
| Relay and integration | A real subprocess and loopback HTTP upstream cover framed streaming, denial of management operations and truncated responses. A modeled engine covers approved launch, refusal before launch, stopped-writer ordering, read-only export, AF02 PASS and FAIL, extra-file rejection, interruption, recovery status and one-use approval. The live probe checks mount limits, uid, write scope boundaries, and absent network routes before writer launch. |
| Codex | Independently blocked. This iteration changes neither cloud consent nor billing controls. |

### Desktop commands

Use the existing locked dev+core `.venv-operator`. Select an independently approved Python 3.12 Linux image with Bash-compatible build tooling and a standalone OpenCode 2.x Linux binary matching the image architecture. Use a digest-pinned base and the reviewed binary's independently verified SHA256. Provisioning may pull that one approved base image and builds the local fixture. No models are downloaded.

```powershell
& .\scripts\af03-local-smoke.ps1 -Action Preflight
$afBase = Read-Host 'Approved Python 3.12 Linux image including @sha256 digest'
$afBinary = Read-Host 'Path to the approved, extracted standalone Linux opencode binary'
$afBinarySha = Read-Host 'Approved binary SHA256 in lowercase'
$afVersion = Read-Host 'Approved exact Linux OpenCode version (2.x.y)'
$afImage = (& .\scripts\af03-local-smoke.ps1 -Action Provision -PythonBase $afBase -OpenCodeBinary $afBinary -OpenCodeSha256 $afBinarySha -OpenCodeVersion $afVersion -ConfirmAction | Select-Object -Last 1)
if ($LASTEXITCODE -ne 0 -or $afImage -cnotmatch '^sha256:[0-9a-f]{64}$') { throw 'Provision did not return an image ID' }
$afPreview = (& .\scripts\af03-local-smoke.ps1 -Action Prepare -ImageId $afImage | Out-String)
if ($LASTEXITCODE -ne 0) { throw 'Prepare failed' }
$afPreview
```

Inspect the printed prompt, image, model digest, capabilities, limits and expiry. Metadata discovery during Prepare consumes no inference. After approving the exact preview, execute once. This grants local inference only for the synthetic task and uses the existing local GPU service.

```powershell
$afRequest = $afPreview | ConvertFrom-Json
& .\scripts\af03-local-smoke.ps1 -Action Execute -RunId $afRequest.request.run_id -Approval $afRequest.approval -ConfirmAction
```

A successful attempt reports an AF02 candidate SHA, a gate receipt, `gate: PASS`, a completed structured provider result, and `resources_removed: true`. A model-generated wrong result can yield `FAIL` with evidence. Evidence and recovery records live under `$env:LOCALAPPDATA\AgentForge\AF03LocalSmoke`. Use a new preview for a new attempt. After interruption, once the original frontend has stopped, use the same run ID for recovery.

```powershell
& .\scripts\af03-local-smoke.ps1 -Action Recover -RunId $afRequest.request.run_id -ConfirmAction
```

Recovery preserves unresolved inference status even after resource removal. To roll back provisioning after reconciliation, remove the fixture image tag with `docker image rm "agentforge-af03-local:$afVersion"`. The operator's existing base image, models and environments are separate.

### Final automated gates

Status **READY_FOR_OPERATOR_SMOKE**. Fresh locked Windows Python 3.12.13 environments used cleared PYTHONPATH. Dev+core sync and pytest exited 0 with **232 passed in 177.60 seconds**. Dev-only sync and pytest exited 0 with **34 passed and 19 skipped in 9.46 seconds**. Ruff, doctor, plan validation, installed fake smoke, PowerShell syntax, Git whitespace and protected-path comparison passed. The focused desktop workflow and transport run passed 9 tests. The managed session performed no Docker image provisioning, actual containment probes, or provider inference. Desktop verification and independent acceptance remain open.
