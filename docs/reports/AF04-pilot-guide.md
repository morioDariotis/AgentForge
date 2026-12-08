# Proposed AF05 recursive pilot

This proposal awaits independent AF04 acceptance, AF05 decomposition approval and separate real-inference consent. The portable plan remains on revision 2. The commands require a later approved plan and a clean, separately accepted baseline. The external runner creates and owns the execution worktree.

| Item | Proposed binding |
|---|---|
| Task | `AF05.01`, implement `format_status(completed, total)` |
| Dependency | Current, independently accepted `AF04.05` event and exact inherited checkpoint in the approved pilot runtime |
| Allowed paths | Read and modify `src/agentforge/pilot_format.py` only |
| Expected behavior | For integer progress pairs, return `completed/total complete` without trailing whitespace. Check `2/5 complete`, `0/0 complete`, and `5/5 complete`. |
| Required gates | `pytest` checks the approved baseline test. `ruff` checks the exact source file with isolated defaults. Both use the pinned, network-disabled verifier. |
| Protected | Every other path, including tests, gates, Git metadata, the portable plan, configuration, lockfile, credentials, the key and the external runner |
| Chain | Qwen 3.5 9B for two attributable attempts, then Qwen 3.6 35B for one attempt after an exact capability check, then human review |

During decomposition, review the [source stub](../../examples/af04/pilot_format_stub.py.example) and [independent test](../../examples/af04/test_af05_pilot_contract.py.example) into the approved baseline as the exact files listed above and `tests/test_af05_pilot_contract.py`. The trusted test asserts the bytes returned by candidate Python running in a child process inside the verifier. Keep the approved test in the baseline and outside the coding projection. Record approved dependency and gate bindings through the existing independent mechanism. Preserve historical AF00–AF04 acceptance records at their original revisions. Resolve stale evidence before preparing the pilot.

## Provision the offline verifier

Set `$RunnerCheckout` and `$ApprovedRunnerSHA` to an independently approved runner checkout and its full SHA. Keep this checkout separate from the target and use its installed, pinned executable throughout. Supply an approved wheelhouse containing the portable wheels and the locked Linux amd64 Ruff wheel. The managed Windows cache contained the Windows Ruff wheel; it did not supply the Linux toolchain fixture. The build verifies the wheel hashes from `uv.lock` with no package index and verifies the local base before provisioning.

The exact wheelhouse contents for this platform are `iniconfig-2.3.1-py3-none-any.whl`, `packaging-26.4-py3-none-any.whl`, `pluggy-1.7.0-py3-none-any.whl`, `pygments-2.21.0-py3-none-any.whl`, `pytest-9.2.0-py3-none-any.whl`, and `ruff-0.17.6-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl`. Their source URLs and SHA-256 digests are recorded in the unchanged [dependency lock](../../uv.lock).

```powershell
Set-Location -LiteralPath $RunnerCheckout
if ((git rev-parse HEAD).Trim() -ne $ApprovedRunnerSHA -or (git status --porcelain)) {
    throw 'The external runner must be clean and at the independently approved SHA.'
}
$env:PYTHONPATH = $null
$env:UV_OFFLINE = '1'
uv sync --locked --extra dev --extra core --extra gui --python 3.12
if ($LASTEXITCODE) { throw 'Install the locked runner from the approved dependency cache.' }
$Docker = (Get-Command docker.exe -CommandType Application).Source
$CodingImage = 'sha256:487991a7179f2430fb303c24ca963a6aa2ab58f789889a0d8d572f18f07c27fc'
$BaseTag = 'agentforge-af03-local:2.4.3'
$Found = & $Docker image inspect --format '{{.Id}}' $BaseTag
if ($LASTEXITCODE -or $Found.Trim() -ne $CodingImage) { throw 'The approved local base image is absent.' }
$Wheelhouse = Read-Host 'Approved offline wheelhouse directory'
$BuildContext = Join-Path $env:LOCALAPPDATA ('AgentForge/AF04Verifier-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $BuildContext -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $BuildContext 'wheels') | Out-Null
Copy-Item -LiteralPath 'examples/af04/verifier.Dockerfile' -Destination (Join-Path $BuildContext 'Dockerfile')
Get-ChildItem -LiteralPath $Wheelhouse -Filter '*.whl' -File | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $BuildContext 'wheels')
}
uv export --locked --extra dev --no-emit-project -o (Join-Path $BuildContext 'locked.txt')
if ($LASTEXITCODE) { throw 'Locked export failed.' }
& $Docker build --network none --pull=false --platform linux/amd64 --build-arg "AF04_BASE=$BaseTag" --tag 'agentforge-af04-verifier:locked' $BuildContext
if ($LASTEXITCODE) { throw 'Offline image build failed. Check the approved wheelhouse and base image.' }
$VerifierImage = (& $Docker image inspect --format '{{.Id}}' 'agentforge-af04-verifier:locked').Trim()
if ($LASTEXITCODE -or $VerifierImage -notmatch '^sha256:[a-f0-9]{64}$') { throw 'Missing verifier image ID.' }
$env:AF04_BOUNDARY_IMAGE = $CodingImage
$env:AF04_VERIFIER_IMAGE = $VerifierImage
$env:AF04_VERIFIER_PYTHON = '3.12.16'
$env:AF04_VERIFIER_PYTEST = '9.2.0'
$env:AF04_VERIFIER_RUFF = '0.17.6'
uv run --locked --no-sync pytest -q -p no:cacheprovider tests/test_isolated_verifier.py -k desktop_verifier
if ($LASTEXITCODE) { throw 'Inspect verifier evidence before a pilot preview.' }
```

## Prepare the separately approved pilot

Set `$TargetRepository` to the canonical target checkout, distinct from `$RunnerCheckout`. Set `$AcceptedPilotBaseline` and `$ApprovedPilotRevision` from the independent decomposition decision. In desktop PowerShell, keep the runner and image variables above.

```powershell
$Operator = Read-Host 'Operator identity'
$ApprovalReference = Read-Host 'Independent pilot plan, scope, gates and local capability approval reference'
$Control = Join-Path $env:LOCALAPPDATA ('AgentForge/AF05Pilot-' + $AcceptedPilotBaseline.Substring(0,12))
$SchedulerConfig = Join-Path $Control 'scheduler.json'
$PilotArgs = @('--repo',$TargetRepository,'--workspace',$Control,'--docker',$Docker,'--baseline',$AcceptedPilotBaseline,'--revision',$ApprovedPilotRevision,'--operator',$Operator,'--reference',$ApprovalReference,'--coding-image',$CodingImage,'--verifier-image',$VerifierImage,'--python-version',$env:AF04_VERIFIER_PYTHON)
uv run --locked --no-sync python -I examples/af04/pilot-config.py @PilotArgs
if ($LASTEXITCODE) { throw 'The approved runtime, proposal or baseline does not match.' }
uv run --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig dry-run
uv run --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig preflight AF05.01
uv run --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig ready AF05.01 --reviewer $Operator --reference $ApprovalReference --confirm
if ($LASTEXITCODE) { throw 'Task is blocked.' }
$Preview = uv run --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig prepare --mode step --task AF05.01 | ConvertFrom-Json
if ($LASTEXITCODE -or -not $Preview.approval_digest) { throw 'No exact execution approval is available.' }
$Preview | ConvertTo-Json -Depth 20
```

Stop after the preview. Obtain operator consent for the exact model, context, image, candidate and preview digest. After that separate decision, use the same machine and one frontend.

```powershell
$Run = $Preview.preview.id
$ConfirmedDigest = Read-Host 'Paste the exact operator-approved execution digest'
uv run --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig execute $Run --digest $ConfirmedDigest --confirm
uv run --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig dry-run
```

For interrupted work, reconcile the exact run ID. Use `--snapshot` for a clean unattached checkpoint only when independently reviewed. If inference termination is uncertain, provide `--upstream-stopped` only with independent evidence that actual inference stopped. Use `reverify` to check a settled candidate whose verification was interrupted. Each replacement coding attempt requires a fresh preview and consent. The `review` operation produces an exact AF02 ticket for a separate acceptance decision.

```powershell
$RecoveryReference = Read-Host 'Independent recovery evidence reference'
uv run --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig recover $Run --reviewer $Operator --reference $RecoveryReference --confirm
# If the recovery result identifies a settled candidate awaiting verification:
uv run --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig reverify $Run --reviewer $Operator --reference $RecoveryReference --confirm
uv run --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig review $Run
```

For GUI use, open `af --repo $TargetRepository gui --config $SchedulerConfig` from the pinned runner. In Tasks choose AF05 and the authorized task. In Profiles review preflight and model identity. In Execution select Dry Run first, then Step and Preview. Review the proposal, use Approve preview after consent, then Start. The Execution tab displays bounded status and supports Pause, Cancel, Recover, Resume verification, and signed evidence inspection. Use the CLI for reconciliation that requires explicit upstream proof or an unattached checkpoint SHA.
