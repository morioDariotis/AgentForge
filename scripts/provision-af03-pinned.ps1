param([switch]$ConfirmAction)

$ErrorActionPreference = 'Stop'
if (-not $ConfirmAction) {
    throw 'Pass -ConfirmAction to download the pinned OpenCode archive and pull the official Python base.'
}
$docker = (Get-Command docker.exe -CommandType Application).Source
$tar = (Get-Command tar.exe -CommandType Application).Source
$dockerOptions = @('--host', 'npipe:////./pipe/docker_engine')
$engine = & $docker @dockerOptions info --format '{{.OSType}}/{{.Architecture}}'
if ($LASTEXITCODE) { throw 'Docker Desktop engine metadata unavailable.' }
switch -Regex ($engine) {
    '^linux/(amd64|x86_64)$' {
        $arch = 'amd64'
        $asset = 'opencode-linux-x64.tar.gz'
        $expected = '1bf509e8055b00693bf14d1623fd74712a7c6c107565e2acf38044944e7535d7'
    }
    '^linux/(arm64|aarch64)$' {
        $arch = 'arm64'
        $asset = 'opencode-linux-arm64.tar.gz'
        $expected = '6c7390a391917b0c241a1530b2efb40ac7255d9a2c49dd363f5c7dc8178adaeb'
    }
    default { throw "Unsupported Docker architecture: $engine" }
}

$base = 'docker.io/library/python:3.12.16-bookworm'
$manifest = & $docker @dockerOptions buildx imagetools inspect $base --raw | Out-String
if ($LASTEXITCODE) { throw 'Python image registry metadata unavailable.' }
$matching = @(($manifest | ConvertFrom-Json).manifests | Where-Object {
    $_.platform.os -ceq 'linux' -and $_.platform.architecture -ceq $arch
})
if ($matching.Count -ne 1 -or $matching[0].digest -cnotmatch '^sha256:[0-9a-f]{64}$') {
    throw 'Expected one immutable Python manifest for the Docker engine architecture.'
}
$pythonBase = "$base@$($matching[0].digest)"
$version = '2.4.3'
$url = "https://github.com/anomalyco/opencode/releases/download/v$version/$asset"
$work = Join-Path $env:LOCALAPPDATA ('AgentForge/AF03LocalSmoke/download-' + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $work -Force
$archive = Join-Path $work $asset
Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $archive
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant() -cne $expected) {
    throw 'Archive does not match the SHA256 published in GitHub release metadata.'
}
$members = @(& $tar -tzf $archive)
if ($LASTEXITCODE) { throw 'Could not list the verified OpenCode archive.' }
$binaryMembers = @($members | Where-Object { $_ -cmatch '^(?:[.]/)?(?:opencode-linux-(?:x64|arm64)/)?opencode$' })
if ($binaryMembers.Count -ne 1) { throw 'Expected one standalone OpenCode executable.' }
& $tar -xzf $archive -C $work -- $binaryMembers[0]
if ($LASTEXITCODE) { throw 'Could not extract the verified OpenCode executable.' }
$binary = Join-Path $work $binaryMembers[0]
$binarySha = (Get-FileHash -LiteralPath $binary -Algorithm SHA256).Hash.ToLowerInvariant()

$provision = @{
    Action = 'Provision'; PythonBase = $pythonBase; OpenCodeBinary = $binary
    OpenCodeSha256 = $binarySha; OpenCodeVersion = $version; ConfirmAction = $true
}
$output = @(& (Join-Path $PSScriptRoot 'af03-local-smoke.ps1') @provision)
if ($LASTEXITCODE -ne 0 -or $output[-1] -cnotmatch '^sha256:[0-9a-f]{64}$') {
    throw 'Pinned AF03 image provisioning failed.'
}
$image = $output[-1]

$check = @'
import json
import os
import pathlib
import runpy
import subprocess

home = pathlib.Path("/tmp/af03-config")
directory = home / ".config" / "opencode"
directory.mkdir(parents=True)
model = "qwen3.5:9b"
config = runpy.run_path("/opt/agentforge/run_opencode.py")["config"](model, 12345, 8192)
(directory / "opencode.json").write_text(json.dumps(config))
env = {**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(directory.parent),
       "XDG_DATA_HOME": str(home / "data"), "XDG_STATE_HOME": str(home / "state"),
       "XDG_CACHE_HOME": str(home / "cache")}
raw = subprocess.check_output(
    ["/usr/local/bin/opencode", "debug", "config", "--standalone"], env=env, timeout=30
)
provider = json.loads(raw)["providers"]["af-local"]
assert provider["package"] == "@opencode/ai/providers/openai-compatible"
assert provider["settings"]["baseURL"] == "http://127.0.0.1:12345/v1"
assert provider["models"][model]["modelID"] == model
'@
$checkOptions = @(
    'run', '--rm', '-i', '--pull', 'never', '--network', 'none', '--read-only',
    '--user', '65532:65532', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
    '--tmpfs', '/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777', '--entrypoint', '/usr/local/bin/python', $image, '-'
)
$check | & $docker @dockerOptions @checkOptions
if ($LASTEXITCODE) { throw 'Offline OpenCode provider configuration check failed.' }
Write-Output $image
