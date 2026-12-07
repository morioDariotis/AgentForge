# AF03 Docker execution follow-up

The operator verified WSL2, the Docker Desktop Linux engine, and GitHub access from desktop PowerShell. These observations describe the desktop session. The managed session used mocked Docker calls. GitHub preflight verified `morioDariotis`, private visibility, remote master at `e221ac075e45680b67a9970ae8fb086d641a69cc`, and the starting remote review branch at `5bb9937fd399e63af02470724b75557daa3d8fcc`, which preserved the eight previous fixes.

## Implemented offline boundary

The lifecycle primitive uses the explicit local engine, a provisioned image ID, disabled image pulls, a disabled container network, a read-only root, a non-root identity, dropped capabilities, and bounded CPU, RAM, processes, output and runtime. It rejects images with declared volumes. Each run records the assigned identity before creation and the full container ID before start. Cleanup checks the ownership label against the run ID and removes the identified container by full ID. Failed or ambiguous cleanup leaves a reconciliation record. The workspace validator covers the bounded single-file export format and returns validated bytes without extracting archive paths onto the host.

## Desktop PowerShell workflow

Run the read-only access check from the repository root.

```powershell
& .\scripts\af03-docker-fixture.ps1 -Action Preflight
```

Expect `linux` and exit 0. For the offline fixture, approve a digest-qualified BusyBox-compatible Linux image containing `/bin/echo`. Enter its exact approved registry reference when prompted. This explicit provisioning downloads that image only. It downloads no models and uses no provider allowance.

```powershell
$afBase = Read-Host 'Approved base image reference including @sha256 digest'
if ($afBase -cnotmatch '^[A-Za-z0-9][A-Za-z0-9./:_-]*@sha256:[0-9a-f]{64}$') { throw 'Expected an approved immutable registry reference' }
docker pull $afBase
if ($LASTEXITCODE) { throw 'Base pull failed' }
docker build --pull=false --network none --build-arg "BASE_IMAGE=$afBase" -f deploy/af03-offline.Dockerfile -t agentforge-af03-offline:fixture deploy
if ($LASTEXITCODE) { throw 'Fixture build failed' }
$afImage = docker image inspect --format '{{.Id}}' agentforge-af03-offline:fixture
if ($LASTEXITCODE) { throw 'Fixture image lookup failed' }
uv sync --locked --extra dev --extra core --python 3.12
if ($LASTEXITCODE) { throw 'Locked sync failed' }
& .\scripts\af03-docker-fixture.ps1 -Action Probe -ImageId $afImage -ConfirmAction
```

The expected result is JSON with `fixture_observed: true`, `exit_code: 0` and `process_state: COMPLETED`. This verifies the offline lifecycle path for a fixed echo command. Records are under `$env:LOCALAPPDATA\AgentForge\AF03DockerFixture`. For an interrupted run, first close or stop the original frontend, then use its exact recorded ID.

```powershell
$afRunId = Read-Host 'Run ID from lifecycle.json'
& .\scripts\af03-docker-fixture.ps1 -Action Recover -RunId $afRunId -ConfirmAction
```

Expect `removed: true` only after owned cleanup. If removal cannot be established, retain the record for reconciliation. To roll back provisioning after cleanup, remove the fixture image tag with `docker image rm agentforge-af03-offline:fixture`. The base image may be shared by other builds.

## Open work

OpenCode inference needs a network-disabled container with a narrow host-managed channel, for example a bounded stdio bridge over Docker exec to a loopback-only relay. That bridge must authorize only the selected model and allowlisted inference operations before forwarding to the existing host Ollama service. Exact container OpenCode toolchain resolution, behavioral egress probes, materialization, transfer to an AF02 worktree, trusted checkpoint and gate verification, and exact request preparation and approval are unfinished. The offline fixture has no provider or network access. No OpenCode live smoke command or inference approval is ready.

Codex remains a separate backend. The desktop operator can check the extension CLI by running the documented MXC harmless command from a disposable directory and check managed login with `codex login status`. Return the CLI version, exit status, and redacted login mode only. A successful harmless command would establish startup, with filesystem, network and lifecycle probes still required. Usage & Billing observations and enforceable subscription-only behavior are still required before preparing exact consent for a synthetic inference request. No cloud inference was authorized or attempted. [Codex Windows sandbox documentation](https://learn.chatgpt.com/docs/windows/windows-sandbox) · [OpenAI credit behavior](https://help.openai.com/en/articles/12642688-using-credits-for-flexible-usage-in-chatgpt-personal-plans).

```powershell
codex --version
codex login status
$afCodexProbe = (New-Item -ItemType Directory -Path (Join-Path $env:TEMP ('af03-mxc-' + [guid]::NewGuid().ToString('N')))).FullName
Push-Location -LiteralPath $afCodexProbe
try {
    codex -c windows.sandbox=mxc sandbox --include-managed-config --permission-profile :workspace -- cmd.exe /d /c echo MXC_OK
    $afMxcExit = $LASTEXITCODE
} finally {
    Pop-Location
}
"MXC exit: $afMxcExit"
```

## Automated evidence

Fresh locked Windows Python 3.12.13 environments with cleared PYTHONPATH. Dev+core sync, `af doctor`, `af validate` and `af agents smoke --provider fake --confirm` exited 0. The fake fixture produced six events, FAIL then PASS gate evidence and persisted fixture acceptance. The final dev+core run of `python -m pytest -q -p no:cacheprovider` exited 0 with 209 passed in 153.02 seconds. The Docker and archive tests accounted for 11 passing cases. The separate locked dev-only regression exited 0 with 34 passed and 13 skipped in 9.29 seconds. Repository-wide Ruff, PowerShell syntax parsing, Git whitespace and protected-path checks passed.
