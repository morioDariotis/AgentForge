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

## Final provisioning correction

The original `73781bc` Dockerfile contained literal `+` shell commands after `&&`. The corrected Dockerfile uses a continued, fail-fast instruction. It checks the binary checksum, captures the actual version and help command exit statuses, and checks for all three required flags. A focused regression checks the logical Dockerfile instruction for stray patch commands. The provisioning script continues to build offline after the explicit base pull.

Use the official `docker.io/library/python:3.12.16-bookworm` image and OpenCode **v2.4.3** standalone Linux glibc. The pinned provisioning script selects AMD64 or ARM64 from the Docker Desktop server architecture, resolves the base's platform-specific immutable descriptor using `docker buildx imagetools inspect $base --raw`, and downloads the corresponding GitHub asset. It checks the downloaded archive against a SHA256 pinned from the independently published GitHub release metadata before extracting the executable. It then hashes the verified executable for a second check in the Docker build. [Official Python image](https://hub.docker.com/_/python/tags?name=3.12.16-bookworm) · [Docker manifest inspection](https://docs.docker.com/reference/cli/docker/buildx/imagetools/inspect/) · [OpenCode release assets and SHA256](https://github.com/anomalyco/opencode/releases/expanded_assets/v2.4.3).

| Docker architecture | Official artifact | Published archive SHA256 |
|---|---|---|
| AMD64 | [opencode-linux-x64.tar.gz](https://github.com/anomalyco/opencode/releases/download/v2.4.3/opencode-linux-x64.tar.gz) | `1bf509e8055b00693bf14d1623fd74712a7c6c107565e2acf38044944e7535d7` |
| ARM64 | [opencode-linux-arm64.tar.gz](https://github.com/anomalyco/opencode/releases/download/v2.4.3/opencode-linux-arm64.tar.gz) | `6c7390a391917b0c241a1530b2efb40ac7255d9a2c49dd363f5c7dc8178adaeb` |

Source verification used the v2.4.3 tag. Its CLI defines standalone mode, the model selector, and JSON run output. Its provider schema supports a custom package, base URL and explicitly configured model ID and capabilities. The bundled OpenAI-compatible provider implements the chat route. Provisioning also checks the actual Linux executable's flags and loads the config generated by the repository runner in a network-disabled container. The check calls `debug config` and never starts inference. The Linux build and runtime check remain for the operator. [Tagged CLI arguments](https://github.com/anomalyco/opencode/blob/v2.4.3/packages/cli-rs/crates/cli/src/args.rs) · [Tagged provider schema](https://github.com/anomalyco/opencode/blob/v2.4.3/packages/schema/src/config/provider.ts) · [Tagged OpenAI-compatible provider](https://github.com/anomalyco/opencode/blob/v2.4.3/packages/ai/src/providers/openai-compatible.ts).

From desktop PowerShell at the corrected checkpoint, run this complete provisioning block after authorizing the pinned archive download and Python image pull. It returns an immutable local image ID. No binary search or configuration file assembly is needed.

```powershell
& .\scripts\af03-local-smoke.ps1 -Action Preflight
if ($LASTEXITCODE -ne 0) { throw 'AF03 preflight failed' }
$afImage = (& .\scripts\provision-af03-pinned.ps1 -ConfirmAction | Select-Object -Last 1)
if ($LASTEXITCODE -ne 0 -or $afImage -cnotmatch '^sha256:[0-9a-f]{64}$') { throw 'AF03 provisioning failed' }
$afImage
```

Final locked Windows CPython 3.12.13 gates for the correction passed with cleared PYTHONPATH. Dev+core had 233 passing tests in 179.97 seconds. Dev-only had 35 passing tests and 19 skips in 9.90 seconds. Ruff, doctor, plan validation, the fake smoke, PowerShell syntax, Docker RUN shell syntax, and protected-path comparison passed. The regression pattern also matched the original Git blob. No provider binaries or images were downloaded for this correction and no inference ran.

## Filesystem permissions correction

The operator verified the pinned download and image build at `8f66556b`. Its offline configuration check failed when reading `/opt/agentforge/run_opencode.py` as UID/GID 65532. The corrected image explicitly creates the helper directory as root, then sets it to `0555` and the helper files to `0444` after copying them. The offline check verifies the effective identity, directory traversal, exact helper modes and successful file reads before it loads the provider configuration. The image retains UID/GID 65532. The check still uses a read-only root, dropped capabilities, and Docker network mode `none`.

The Dockerfile's `scratch` default makes the FROM reference valid for static checks. A build without the approved Python base still fails because scratch has no shell or build tools. Both provisioning paths require a digest-pinned base. Cache-only rebuilds resolve the local digest to its image ID and give that ID a temporary localhost-only tag for the default Docker builder. The tag is removed after the build. The rebuild checks the cached archive against the published digest and checks the existing extracted binary against a freshly extracted reference from that verified archive.

From desktop PowerShell at the corrected checkpoint:

```powershell
& .\scripts\af03-local-smoke.ps1 -Action Preflight
if ($LASTEXITCODE -ne 0) { throw 'AF03 preflight failed' }
$afRebuild = @(& .\scripts\provision-af03-pinned.ps1 -RebuildFromCache -ConfirmAction)
$afRebuild
$afImage = $afRebuild[-1]
if ($LASTEXITCODE -ne 0 -or $afImage -cnotmatch '^sha256:[0-9a-f]{64}$') { throw 'AF03 rebuild or offline verification failed' }
```

The rebuild runs offline verification automatically. Expect `AF03_HELPERS_READABLE` before the new image ID. If there are multiple locally cached Python digests, add `-CachedPythonBase $afBase` to the rebuild command, where `$afBase` is the exact `docker.io/library/python:3.12.16-bookworm@sha256:…` reference printed by the original provision run. The script refuses missing or ambiguous artifacts instead of fetching them.

To repeat offline verification only:

```powershell
& .\scripts\provision-af03-pinned.ps1 -VerifyImageId $afImage
```

Final locked Windows CPython 3.12.13 gates for this permissions fix passed. Dev+core had 234 passing tests in 176.79 seconds. Dev-only had 36 passing tests and 19 skips in 9.49 seconds. Ruff, doctor, plan validation, the fake smoke, PowerShell syntax, Git whitespace and protected-path comparison passed. The corrected image was not rebuilt in the managed session. No inference ran.

## OpenCode configuration output parser

The desktop operator confirmed a successful rebuild, helper access and actual OpenCode v2.4.3 configuration loading with image `sha256:be63ab0597781f9c15451ec4fd659e372d8fb14992b56d5fa7603a69a31c744a`. The output is an array containing a document for `/tmp/af03-config/.config/opencode/opencode.json` and a directory record. The selected model, local provider and loopback endpoint appear under the document's `info` field. The old verifier expected a root object and failed to read that output.

The host verifier now requires one matching document with object `info`. It validates the provider package, selected model, text and tool capabilities, context and output limits, exact permissions starting with default deny, and the expected loopback endpoint. Behavioral tests run the same embedded parser on representative output and negative cases. Reuse the operator's image:

```powershell
& .\scripts\provision-af03-pinned.ps1 -VerifyImageId 'sha256:be63ab0597781f9c15451ec4fd659e372d8fb14992b56d5fa7603a69a31c744a'
```

Locked Windows regression passed with 244 dev+core tests and 46 dev-only tests with 19 skipped. Ruff and PowerShell syntax passed. The corrected verifier was exercised with behavioral fixtures. Docker verification remains a desktop step. No downloads or inference were needed.

## Live attempt diagnostics

The desktop operator reported PASS for provisioning, offline configuration, Prepare, exact approval, and live workspace containment on candidate `b021be1` with image `sha256:be63ab0597781f9c15451ec4fd659e372d8fb14992b56d5fa7603a69a31c744a`. Attempt `24234a81f4f44c8fa98f6f019b82ce23` exited 3. Its workspace record shows `WORKSPACE_FAILED`, a passing probe, and removed resources. The writer was removed with uncertain transport, the probe was removed without transport uncertainty, and no exporter started. Desktop inspection found no remaining AgentForge containers or volumes. Inference remains unknown. The missing log at the checked path establishes no cause.

Writer `execution.json` now records the bounded redacted attachment stderr, provider error names, bridge startup marker, frontend and provider exit statuses when reported, time, reason, transport state and separate cleanup state. Request counters distinguish frames received, policy-authorized requests, forwarding attempted, and completed framed responses. An upstream HTTP status is recorded when received. The record is written before cleanup where a result is available, and recovery updates cleanup without clearing transport uncertainty. The runner drains bridge stderr separately from framed stdout. Provider error names and output are untrusted observations.

Run this attachment-only probe against the existing image. It uses Docker's actual interactive stdin/stdout attachment and a host loopback synthetic HTTP server. The container has networking disabled. No Ollama request or inference is made.

```powershell
$env:UV_PROJECT_ENVIRONMENT = Join-Path $PWD '.venv-operator'
$afState = Join-Path $env:LOCALAPPDATA 'AgentForge/AF03LocalSmoke'
$afDocker = (Get-Command docker.exe -CommandType Application).Source
$afOldImage = 'sha256:be63ab0597781f9c15451ec4fd659e372d8fb14992b56d5fa7603a69a31c744a'
uv run --locked --no-sync python -I -m agentforge.docker_transport_probe $afDocker $afState $afOldImage
```

Expect `attachment_probe: true` and one received, authorized, forwarded, and completed **synthetic** request. Rebuild offline because the image helper changed. Review the new preview and enter its digest explicitly.

```powershell
$afBuild = @(& .\scripts\provision-af03-pinned.ps1 -RebuildFromCache -ConfirmAction)
if ($LASTEXITCODE -ne 0) { throw 'AF03 offline rebuild or verification failed' }
$afBuild
$afImage = $afBuild[-1]
$afPreview = (& .\scripts\af03-local-smoke.ps1 -Action Prepare -ImageId $afImage | Out-String)
if ($LASTEXITCODE -ne 0) { throw 'AF03 Prepare failed' }
$afPreview
$afRunId = ($afPreview | ConvertFrom-Json).request.run_id
$afApproval = Read-Host 'Enter the approval digest after reviewing this exact new request'
& .\scripts\af03-local-smoke.ps1 -Action Execute -RunId $afRunId -Approval $afApproval -ConfirmAction
```

For either run ID, inspect the workspace and writer records:

```powershell
$afWorkspace = Get-Content -Raw -LiteralPath (Join-Path $afState "$afRunId/workspace.json") | ConvertFrom-Json
$afWorkspace
Get-Content -Raw -LiteralPath (Join-Path $afState "$($afWorkspace.writer)/lifecycle.json")
Get-Content -Raw -LiteralPath (Join-Path $afState "$($afWorkspace.writer)/execution.json")
```

The old run predates `execution.json`. If resources remain, use `Recover -RunId $afRunId -ConfirmAction` after the original frontend has stopped. If a forwarding attempt lacks completion, correlate the attempt time with the actual Ollama service or supervisor logs and verify whether the request is still active using evidence from that service. Docker removal establishes container cleanup only. If Ollama cannot establish request completion or cancellation, retain UNKNOWN and escalate to the desktop operator before any explicit service-level reconciliation. Never reuse the previous approval.

Locked Windows regression passed with 247 dev+core tests and 46 dev-only tests with 19 skipped. The focused run passed 32 tests. Ruff and scope checks passed. The Docker attachment probe and rebuilt provider helper remain unverified on the desktop.

## OpenCode multi-turn message schema

The desktop operator confirmed a live Docker attachment probe with one received, authorized, forwarded, and completed synthetic request and HTTP 200. Cached rebuild, offline config, preparation, approval, and containment also passed. Real attempt `9d0fb2197eb74f329d3b19c740d1f0fa` received three requests. Two were authorized, forwarded and completed with HTTP 200. The third failed per-message validation before forwarding. The bridge was ready and workspace resources were removed. The rejected field is unknown.

The v2.4.3 OpenAI-compatible provider delegates to the OpenAI Chat serializer. Its tagged schema documents assistant function calls with string IDs, names and arguments, tool results keyed by `tool_call_id`, and the scalar assistant reasoning fields `reasoning_content`, `reasoning` and `reasoning_text`. The host now validates this function-call shape and normalizes one scalar assistant reasoning field to `reasoning_content`. Multiple reasoning fields, malformed tool calls, opaque structured reasoning fields and unsupported message content still fail closed. These changes do not establish which field the desktop request used. [Provider](https://github.com/anomalyco/opencode/blob/v2.4.3/packages/ai/src/providers/openai-compatible.ts) · [Serializer](https://github.com/anomalyco/opencode/blob/v2.4.3/packages/ai/src/protocols/openai-chat.ts).

Rejections now identify the zero-based message index, recognized role, rule and up to eight sanitized field names and JSON types. They do not include field values or request bodies. The regression fixtures cover function calls, tool results, subsequent assistant messages, reasoning aliases, and unsupported structures. This iteration did not run the pinned binary against a synthetic multi-turn provider. The existing attachment probe remains a framing check.

The correction is host-only. Reuse image `sha256:3b7c1d4f940b9898753bc3677bc08a4162f4dc9bf814a54da976ede3397ef530` with a fresh Prepare and separately approved Execute. If another request is rejected, the new writer `execution.json` contains the bounded structure needed to identify the incompatibility. No model invocation was made during this correction.

Locked Windows regression passed with 252 dev+core tests and 46 dev-only tests with 19 skipped. Ruff and Git whitespace checks passed.

## Final generic preservation evidence

- [x] Verified the approved local-first portable plan revision 2 and preserved the original revision bindings.
- [x] Authenticated all four required AF02 PASS receipts for the live generic fixture, whose separate plan remains revision 1.
- [x] Independently checked the exact candidate changes, protected-file preservation, consumed approval and cleanup records, including absence of the writer marker.
- [x] Recorded the live deletion limitation, retained controlled deletion evidence, verified the AF07 deferral boundary, and documented the isolated AF04 verifier prerequisite.
- [x] Independent milestone acceptance by ChatGPT, independent project architect, on 2026-12-08. [Decision and exact bindings](AF03.md#independent-acceptance).

The [final evidence and criterion audit](AF03-final-evidence.md) requests independent acceptance. No inference was rerun.

## Successful local fixture

The desktop operator completed the first real end-to-end local smoke on implementation `a514de29811ae9999be07da66b54d60031f818c2`. Run `0378cac5b2b34dea84b91e4246e1cab5` produced three completed Ollama exchanges with HTTP 200, a candidate containing the exact expected bytes, an authenticated AF02 PASS receipt and removed workspace resources. No inference was rerun for the audit.

The [closure audit](AF03-closure-audit.md) preserves the evidence identifiers and verification limits, classifies every original criterion, and records the generic local adapter gap and proposed AF07 deferral. AF03 remains open.
