param(
    [switch]$ConfirmAction,
    [switch]$RebuildFromCache,
    [string]$CachedPythonBase = '',
    [string]$VerifyImageId = ''
)

$ErrorActionPreference = 'Stop'
if (-not $ConfirmAction -and -not $VerifyImageId) {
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
$state = Join-Path $env:LOCALAPPDATA 'AgentForge/AF03LocalSmoke'
$version = '2.4.3'
if ($VerifyImageId) {
    if ($RebuildFromCache -or $VerifyImageId -cnotmatch '^sha256:[0-9a-f]{64}$') {
        throw 'Verification requires one immutable local image ID.'
    }
    $image = $VerifyImageId
} else {
    if ($RebuildFromCache) {
        if (-not $CachedPythonBase) {
            $rows = @(& $docker @dockerOptions image ls --digests --format '{{.Repository}} {{.Digest}}')
            if ($LASTEXITCODE) { throw 'Could not list locally cached image digests.' }
            $digests = @($rows | ForEach-Object {
                if ($_ -cmatch '^(?:docker[.]io/library/|library/)?python (sha256:[0-9a-f]{64})$') { $Matches[1] }
            } | Sort-Object -Unique)
            if ($digests.Count -ne 1) {
                throw 'Pass -CachedPythonBase with the exact digest-pinned Python base printed by the original provision run.'
            }
            $CachedPythonBase = "$base@$($digests[0])"
        }
        if ($CachedPythonBase -cnotmatch '^docker[.]io/library/python:3[.]12[.]16-bookworm@sha256:[0-9a-f]{64}$') {
            throw 'Expected the original official Python base reference and exact digest.'
        }
        $pythonBase = $CachedPythonBase
        $platform = & $docker @dockerOptions image inspect --format '{{.Os}}/{{.Architecture}}' $pythonBase
        if ($LASTEXITCODE -or $platform -cne "linux/$arch") {
            throw 'The pinned Python base is unavailable locally for the selected architecture.'
        }
        $baseEnv = & $docker @dockerOptions image inspect --format '{{json .Config.Env}}' $pythonBase
        if ($LASTEXITCODE -or 'PYTHON_VERSION=3.12.16' -cnotin ($baseEnv | ConvertFrom-Json)) {
            throw 'The cached Python base does not match the pinned Python release.'
        }
        $cached = Get-ChildItem -LiteralPath $state -Directory -Filter 'download-*' | Sort-Object LastWriteTime -Descending |
            Where-Object {
                $candidate = Join-Path $_.FullName $asset
                (Test-Path -LiteralPath $candidate -PathType Leaf) -and
                    (Get-FileHash -LiteralPath $candidate -Algorithm SHA256).Hash.ToLowerInvariant() -ceq $expected
            } | Select-Object -First 1
        if (-not $cached) { throw 'Verified OpenCode archive not found in the prior desktop download cache.' }
        $work = $cached.FullName
        $archive = Join-Path $work $asset
    } else {
        $manifest = & $docker @dockerOptions buildx imagetools inspect $base --raw | Out-String
        if ($LASTEXITCODE) { throw 'Python image registry metadata unavailable.' }
        $matching = @(($manifest | ConvertFrom-Json).manifests | Where-Object {
            $_.platform.os -ceq 'linux' -and $_.platform.architecture -ceq $arch
        })
        if ($matching.Count -ne 1 -or $matching[0].digest -cnotmatch '^sha256:[0-9a-f]{64}$') {
            throw 'Expected one immutable Python manifest for the Docker engine architecture.'
        }
        $pythonBase = "$base@$($matching[0].digest)"
        $url = "https://github.com/anomalyco/opencode/releases/download/v$version/$asset"
        $work = Join-Path $state ('download-' + [guid]::NewGuid().ToString('N'))
        $null = New-Item -ItemType Directory -Path $work -Force
        $archive = Join-Path $work $asset
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $archive
    }
    if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant() -cne $expected) {
        throw 'Archive does not match the SHA256 published in GitHub release metadata.'
    }
    $members = @(& $tar -tzf $archive)
    if ($LASTEXITCODE) { throw 'Could not list the verified OpenCode archive.' }
    $binaryMembers = @($members | Where-Object { $_ -cmatch '^(?:[.]/)?(?:opencode-linux-(?:x64|arm64)/)?opencode$' })
    if ($binaryMembers.Count -ne 1) { throw 'Expected one standalone OpenCode executable.' }
    $binary = Join-Path $work $binaryMembers[0]
    if ($RebuildFromCache) {
        $verified = Join-Path $state ('verify-' + [guid]::NewGuid().ToString('N'))
        $null = New-Item -ItemType Directory -Path $verified
        & $tar -xzf $archive -C $verified -- $binaryMembers[0]
        if ($LASTEXITCODE) { throw 'Could not extract a checksum reference from the verified archive.' }
        $binarySha = (Get-FileHash -LiteralPath (Join-Path $verified $binaryMembers[0]) -Algorithm SHA256).Hash.ToLowerInvariant()
        if ((Get-FileHash -LiteralPath $binary -Algorithm SHA256).Hash.ToLowerInvariant() -cne $binarySha) {
            throw 'Cached executable differs from the verified archive member.'
        }
    } else {
        & $tar -xzf $archive -C $work -- $binaryMembers[0]
        if ($LASTEXITCODE) { throw 'Could not extract the verified OpenCode executable.' }
        $binarySha = (Get-FileHash -LiteralPath $binary -Algorithm SHA256).Hash.ToLowerInvariant()
    }

    $provision = @{
        Action = 'Provision'; PythonBase = $pythonBase; OpenCodeBinary = $binary
        OpenCodeSha256 = $binarySha; OpenCodeVersion = $version; ConfirmAction = $true; CachedBaseOnly = $RebuildFromCache
    }
    $output = @(& (Join-Path $PSScriptRoot 'af03-local-smoke.ps1') @provision)
    if ($LASTEXITCODE -ne 0 -or $output[-1] -cnotmatch '^sha256:[0-9a-f]{64}$') {
        throw 'Pinned AF03 image provisioning failed.'
    }
    $image = $output[-1]
}

$check = @'
import json
import os
import pathlib
import runpy
import stat
import subprocess


def verify_config(raw, expected_path, model, expected_permissions):
    entries = json.loads(raw)
    if not isinstance(entries, list) or any(
        not isinstance(entry, dict)
        or not isinstance(entry.get("type"), str)
        or not isinstance(entry.get("path"), str)
        for entry in entries
    ):
        raise ValueError("Malformed OpenCode configuration entries")
    documents = [entry for entry in entries if entry["type"] == "document" and entry["path"] == expected_path]
    if len(documents) != 1 or not isinstance(documents[0].get("info"), dict):
        raise ValueError("Expected exactly one OpenCode configuration document with object info")
    info = documents[0]["info"]
    try:
        provider = info["providers"]["af-local"]
        selected = provider["models"][model]
        capabilities = selected["capabilities"]
        limits = selected["limit"]
        valid = (
            info["model"] == {"providerID": "af-local", "model": model}
            and provider["package"] == "@opencode/ai/providers/openai-compatible"
            and provider["settings"]["baseURL"] == "http://127.0.0.1:12345/v1"
            and selected["modelID"] == model
            and capabilities["tools"] is True
            and capabilities["input"] == ["text"] and capabilities["output"] == ["text"]
            and limits["context"] == 8192 and limits["output"] == 1024
            and info["permissions"] == expected_permissions
            and expected_permissions[0] == {"action": "*", "resource": "*", "effect": "deny"}
        )
    except (KeyError, TypeError, IndexError) as exc:
        raise ValueError("Malformed OpenCode configuration document") from exc
    if not valid:
        raise ValueError("OpenCode configuration differs from the approved offline settings")


helpers = pathlib.Path("/opt/agentforge")
assert (os.geteuid(), os.getegid()) == (65532, 65532)
assert helpers.is_dir() and os.access(helpers, os.R_OK | os.X_OK)
for name in ("container_bridge.py", "export_workspace.py", "probe_workspace.py", "run_opencode.py"):
    path = helpers / name
    metadata = path.lstat()
    assert stat.S_ISREG(metadata.st_mode) and stat.S_IMODE(metadata.st_mode) == 0o444, name
    with path.open("rb") as stream:
        assert stream.read(1), name
print("AF03_HELPERS_READABLE", flush=True)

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
verify_config(raw, str(directory / "opencode.json"), model, config["permissions"])
'@
$checkOptions = @(
    'run', '--rm', '-i', '--pull', 'never', '--network', 'none', '--read-only',
    '--user', '65532:65532', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
    '--tmpfs', '/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777', '--entrypoint', '/usr/local/bin/python', $image, '-'
)
$check | & $docker @dockerOptions @checkOptions
if ($LASTEXITCODE) { throw 'Offline OpenCode provider configuration check failed.' }
Write-Output $image
