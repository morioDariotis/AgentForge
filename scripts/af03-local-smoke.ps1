param(
    [Parameter(Mandatory)]
    [ValidateSet('Preflight', 'Provision', 'Prepare', 'Execute', 'Recover')]
    [string]$Action,
    [string]$ImageId = '',
    [string]$RunId = '',
    [string]$Approval = '',
    [string]$PythonBase = '',
    [string]$OpenCodeBinary = '',
    [string]$OpenCodeSha256 = '',
    [string]$OpenCodeVersion = '',
    [switch]$ConfirmAction
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$docker = (Get-Command docker.exe -CommandType Application).Source
$state = Join-Path $env:LOCALAPPDATA 'AgentForge/AF03LocalSmoke'
$env:UV_PROJECT_ENVIRONMENT = Join-Path $repo '.venv-operator'
$dockerOptions = @('--host', 'npipe:////./pipe/docker_engine')

if ($Action -in @('Provision', 'Execute', 'Recover') -and -not $ConfirmAction) {
    throw "$Action requires -ConfirmAction."
}
if ($Action -eq 'Provision') {
    if ($PythonBase -cnotmatch '^[A-Za-z0-9][A-Za-z0-9./:_-]*@sha256:[0-9a-f]{64}$' -or
        $OpenCodeSha256 -cnotmatch '^[0-9a-f]{64}$' -or $OpenCodeVersion -cnotmatch '^2[.]\d+[.]\d+$') {
        throw 'Supply the approved digest-pinned Python image, OpenCode SHA256 and exact 2.x.y version.'
    }
    if ((Get-FileHash -LiteralPath $OpenCodeBinary -Algorithm SHA256).Hash.ToLowerInvariant() -cne $OpenCodeSha256) {
        throw 'The downloaded OpenCode binary does not match the approved checksum.'
    }
    $context = Join-Path $state ('provision-' + [guid]::NewGuid().ToString('N'))
    $null = New-Item -ItemType Directory -Path $context -Force
    Copy-Item -LiteralPath $OpenCodeBinary -Destination (Join-Path $context 'opencode')
    foreach ($file in @('af03-local.Dockerfile', 'export_workspace.py', 'probe_workspace.py', 'run_opencode.py')) {
        Copy-Item -LiteralPath (Join-Path $repo "deploy/$file") -Destination $context
    }
    Copy-Item -LiteralPath (Join-Path $repo 'src/agentforge/container_bridge.py') -Destination $context
    Write-Output "Pulling approved base $PythonBase and building from explicit inputs."
    & $docker @dockerOptions pull $PythonBase
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    $tag = "agentforge-af03-local:$OpenCodeVersion"
    $build = @(
        'build', '--pull=false', '--network', 'none',
        '--build-arg', "PYTHON_BASE=$PythonBase", '--build-arg', "OPENCODE_SHA256=$OpenCodeSha256",
        '--build-arg', "OPENCODE_VERSION=$OpenCodeVersion",
        '-f', (Join-Path $context 'af03-local.Dockerfile'), '-t', $tag, $context
    )
    & $docker @dockerOptions @build
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    & $docker @dockerOptions image inspect --format '{{.Id}}' $tag
    exit $LASTEXITCODE
}

$options = @($Action, '--docker', $docker, '--state', $state)
if ($Action -eq 'Prepare') { $options += @('--image', $ImageId) }
if ($Action -in @('Execute', 'Recover')) { $options += @('--run-id', $RunId) }
if ($Action -eq 'Execute') { $options += @('--approval', $Approval) }
Push-Location -LiteralPath $repo
try {
    uv run --locked --no-sync python -I -m agentforge.local_smoke @options
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
