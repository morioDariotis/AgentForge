param(
    [string]$PythonBase = 'docker.io/library/python:3.12.16-bookworm@sha256:1e779b7cd34cfa31225685e16e8a09af62eebdc4901ad95e9858c4764338b596',
    [string]$State = (Join-Path $env:LOCALAPPDATA 'AgentForge/AF05NativeBuilds')
)

$ErrorActionPreference = 'Stop'
if ($PythonBase -cnotmatch '^docker[.]io/library/python:3[.]12[.]16-bookworm@sha256:[0-9a-f]{64}$') {
    throw 'Select the reviewed digest-pinned local Python 3.12.16 image.'
}
$docker = (Get-Command docker.exe -CommandType Application).Source
$repo = Split-Path -Parent $PSScriptRoot
$base = & $docker --context default image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' $PythonBase
if ($LASTEXITCODE -or $base -cnotmatch '^(sha256:[0-9a-f]{64}) linux/(amd64|arm64)$') {
    throw 'The exact local Python image is unavailable in the default Linux Docker context.'
}
$baseId = $Matches[1]
$id = [guid]::NewGuid().ToString('N')
$context = Join-Path $State $id
$null = New-Item -ItemType Directory -Force -Path $context
foreach ($file in @('af05-native.Dockerfile', 'generic_workspace.py', 'probe_workspace.py')) {
    Copy-Item -LiteralPath (Join-Path $repo "deploy/$file") -Destination $context
}
foreach ($file in @('native_context.py', 'native_limits.py', 'native_tools.py', 'native_worker.py', 'container_bridge.py', 'workspace_bundle.py')) {
    Copy-Item -LiteralPath (Join-Path $repo "src/agentforge/$file") -Destination $context
}
$temporaryBase = "localhost/agentforge-af05-native-python:$id"
$tag = "agentforge-af05-native:1.0.3-$id"
& $docker --context default image tag $baseId $temporaryBase
if ($LASTEXITCODE) { throw 'Could not tag the exact local base.' }
try {
    & $docker --context default build --builder default --pull=false --network none `
        --build-arg "PYTHON_BASE=$temporaryBase" -t $tag -f (Join-Path $context 'af05-native.Dockerfile') $context
    if ($LASTEXITCODE) { throw 'Offline native image build failed.' }
} finally {
    & $docker --context default image rm $temporaryBase | Out-Null
}
$image = & $docker --context default image inspect --format '{{.Id}}' $tag
if ($LASTEXITCODE -or $image -cnotmatch '^sha256:[0-9a-f]{64}$') { throw 'Immutable native image ID is unavailable.' }
Write-Output $image
