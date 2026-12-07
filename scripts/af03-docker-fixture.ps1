param(
    [Parameter(Mandatory)]
    [ValidateSet('Preflight', 'Probe', 'Recover')]
    [string]$Action,
    [string]$ImageId,
    [string]$RunId,
    [switch]$ConfirmAction
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$docker = (Get-Command docker.exe -CommandType Application).Source
$state = Join-Path $env:LOCALAPPDATA 'AgentForge\AF03DockerFixture'

if ($Action -eq 'Preflight') {
    $engineType = & $docker --host 'npipe:////./pipe/docker_engine' info --format '{{.OSType}}'
    if ($LASTEXITCODE -ne 0) { exit 3 }
    if ($engineType -cne 'linux') {
        Write-Output 'The desktop Docker engine must be in Linux container mode.'
        exit 3
    }
    Write-Output $engineType
    exit 0
}

if (-not $ConfirmAction) {
    throw 'Probe and Recover require -ConfirmAction.'
}
if ($Action -eq 'Probe' -and $ImageId -cnotmatch '^sha256:[0-9a-f]{64}$') {
    throw 'Probe requires an explicitly provisioned local image ID.'
}
if ($Action -eq 'Recover' -and $RunId -cnotmatch '^[0-9a-f]{32}$') {
    throw 'Recover requires the run ID from the trusted lifecycle record.'
}

$program = @'
import json
import sys
from pathlib import Path
from threading import Event

from agentforge.docker_backend import DockerBackend

action, executable, state, value = sys.argv[1:]
root = Path(state)
root.mkdir(parents=True, exist_ok=True)
backend = DockerBackend(Path(executable), root)
if action == "Recover":
    complete = backend.recover(value)
    print(json.dumps({"run_id": value, "removed": complete}))
    raise SystemExit(0 if complete else 3)

result = backend.run_offline(value, ("/bin/echo", "AF03_OFFLINE_FIXTURE"), 30, 4096, Event())
observed = (
    result.exit_code == 0 and result.status == "EXITED"
    and result.process_state == "COMPLETED" and result.stdout.strip() == b"AF03_OFFLINE_FIXTURE"
)
print(json.dumps({
    "fixture_observed": observed, "status": result.status, "exit_code": result.exit_code,
    "process_state": result.process_state, "detail": result.detail,
}))
raise SystemExit(0 if observed else 3)
'@

$value = if ($Action -eq 'Probe') { $ImageId } else { $RunId }
Push-Location -LiteralPath $repo
try {
    $program | uv run --locked --no-sync python -I - $Action $docker $state $value
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
