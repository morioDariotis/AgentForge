# AF03 generic fixture provider capability

Base `de9eaa317499d3a366774847f175643887211ad5`. **R01 is BLOCKED.** The selected local model configuration has no supported tool for unlinking a single approved file with shell access denied. The original generic test and preview scope remain in place.

## Effective catalog evidence

An actual pinned OpenCode v2.4.3 executable ran in a disposable, network-disabled Docker container from image `sha256:3b7c1d4f940b9898753bc3677bc08a4162f4dc9bf814a54da976ede3397ef530`. The probe passed the checked-in generic runner into scratch storage, used its real `af-local/qwen3.5:9b` configuration and exact fixture read/edit rules, and started with synthetic files only. The first request had no tools and the next request advertised `edit`, `opencode_worktree_remove`, `read` and `write`. Both exchanges received HTTP 200 from a fixed local synthetic server. The attached frontend exited 0 and Docker cleanup completed. The server returned only canned text and never executed any tool or model inference.

The tagged model policy hides `patch` for Qwen. `edit` changes the content of an existing file and `write` creates or overwrites a file. Empty content leaves a file in place, which fails the independent absence gate. The observed worktree tool targets a saved worktree and its strategy. It cannot safely stand in for per-file unlink. The patch tool accepts a file delete instruction, but it was absent in the effective Qwen catalog. [Pinned model policy](https://github.com/anomalyco/opencode/blob/v2.4.3/packages/core/src/tool/model-policy.ts) · [Edit](https://github.com/anomalyco/opencode/blob/v2.4.3/packages/core/src/tool/plugin/edit.ts) · [Write](https://github.com/anomalyco/opencode/blob/v2.4.3/packages/core/src/tool/plugin/write.ts) · [Patch](https://github.com/anomalyco/opencode/blob/v2.4.3/packages/core/src/tool/plugin/patch.ts) · [Worktree API](https://github.com/anomalyco/opencode/blob/v2.4.3/packages/core/src/plugin/skill/opencode/api/worktree.md).

## Proposed fixture split

Approve a separate live nonempty fixture that verifies one existing-file modification, one addition, and preservation of the existing obsolete file. Keep the current controlled generic deletion fixture and its independent absence gate, explicit deletion approval, stopped-export validation, and unauthorized-deletion regression. Record live file deletion as blocked for this provider configuration until a separately reviewed, explicitly scoped unlink tool is available. The split would change the desktop test's approved scope and needs a separate decision before implementation. This report grants no approval for the split or live inference.

## Reproduce the catalog check

From desktop PowerShell at the reviewed checkpoint, reuse the existing image and locked operator environment. The command needs no Docker rebuild or Ollama connection. It prints only tool names and probe status from the synthetic exchange.

```powershell
$env:UV_PROJECT_ENVIRONMENT = Join-Path $PWD '.venv-operator'
$afDocker = (Get-Command docker.exe -CommandType Application).Source
$afProbeState = Join-Path $env:LOCALAPPDATA 'AgentForge/AF03ToolCatalog'
$afImage = 'sha256:3b7c1d4f940b9898753bc3677bc08a4162f4dc9bf814a54da976ede3397ef530'
uv run --locked --no-sync python -I -m agentforge.opencode_tool_probe $afDocker $afProbeState $afImage --runner (Join-Path $PWD 'deploy/run_opencode.py')
if ($LASTEXITCODE -ne 0) { throw 'Synthetic OpenCode catalog check failed' }
```

Expect `catalog_observed: true` and the four recorded tool names. Hold the existing deletion-bearing live fixture pending the scope decision.

The architect subsequently approved the fixture split. The deletion-bearing case remains controlled. The [live preservation workflow](AF03-generic-handoff.md#desktop-workflow) uses new approval and checks modification, addition, and exact preservation of the obsolete and protected files. Live deletion stays blocked.

## AF04 integration note

Treat `AgentResult.EXITED` as provider execution completion. The scheduler must wait for authenticated, candidate-bound AF02 outcomes and follow the independently approved gate policy before treating verification as passed. A FAIL receipt can drive a bounded repair decision. Missing receipts or uncertain process state require reconciliation. The generic adapter currently permits independently approved file gates only.

An approved command or test gate needs a separate isolated verifier. It must bind the exact candidate, gate definition, image/toolchain, resource and time limits, and allowed inputs. Materialize read-only candidate contents with tightly scoped writable scratch. Deny network and host credentials by default, avoid trusted state and broad host mounts, attest the effective process and filesystem boundary, and persist bounded output and termination or uncertainty before creating the signed AF02 receipt. Never send generated code or tests to the unrestricted host executor. AF04 implementation has not started.

Locked Windows Python 3.12.13 focused checks passed with 23 tests. Ruff, whitespace and protected-path comparison passed.
