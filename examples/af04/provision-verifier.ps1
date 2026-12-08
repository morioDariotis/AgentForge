[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{40}$')][string]$RunnerSha,
    [Parameter(Mandatory)][string]$State,
    [ValidateSet('Wheelhouse', 'Build', 'All', 'List')][string]$Phase = 'All'
)

$ErrorActionPreference = 'Stop'
$runner = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$statePath = [IO.Path]::GetFullPath($State)
if ($statePath -eq $runner -or $statePath.StartsWith($runner.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Use an operator-private state directory outside the runner checkout.'
}
$priorDockerContext = [Environment]::GetEnvironmentVariable('DOCKER_CONTEXT', 'Process')
Push-Location -LiteralPath $runner
try {
    if ((git rev-parse HEAD) -cne $RunnerSha -or @(git status --porcelain).Count) {
        throw 'The runner must be clean and at the exact reviewed SHA.'
    }
    $env:PYTHONPATH = $null
    $env:UV_OFFLINE = '1'
    $env:UV_PYTHON_DOWNLOADS = 'never'
    uv sync --offline --locked --extra dev --extra core --python 3.12
    if ($LASTEXITCODE) { throw 'Provision the existing locked Windows environment from your approved cache.' }
    $lockReader = @'
import json, re, tomllib
from pathlib import Path
from urllib.parse import urlsplit

packages = tomllib.loads(Path("uv.lock").read_text(encoding="utf-8"))["package"]
names = {"iniconfig", "packaging", "pluggy", "pygments", "pytest", "ruff"}
result = []
for name in sorted(names):
    rows = [p for p in packages if p["name"] == name]
    if len(rows) != 1 or rows[0]["source"] != {"registry": "https://pypi.org/simple"}:
        raise SystemExit(f"Unexpected lock source for {name}")
    package = rows[0]
    eligible = []
    for wheel in package["wheels"]:
        url = urlsplit(wheel["url"])
        filename = url.path.rsplit("/", 1)[-1]
        suffix = "-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl" if name == "ruff" else "-py3-none-any.whl"
        if not filename.endswith(suffix):
            continue
        exact = name.replace("-", "_") + "-" + package["version"] + suffix
        if (filename != exact or url.scheme != "https" or url.netloc != "files.pythonhosted.org"
                or url.query or url.fragment or not re.fullmatch(r"sha256:[0-9a-f]{64}", wheel["hash"])):
            raise SystemExit(f"Unsafe lock entry for {name}")
        eligible.append(dict(name=name, version=package["version"], filename=filename,
                             url=wheel["url"], sha256=wheel["hash"][7:]))
    if len(eligible) != 1:
        raise SystemExit(f"Expected one supported Linux wheel for {name}")
    result.extend(eligible)
print(json.dumps(result))
'@
    $selection = $lockReader | uv run --offline --locked --no-sync python -I -
    if ($LASTEXITCODE) { throw 'Unable to select exact lockfile wheels.' }
    # Windows PowerShell 5.1 emits a JSON array as one pipeline object.
    $wheels = ConvertFrom-Json -InputObject ($selection -join "`n")
    $wheels | Format-List name,version,filename,url,sha256 | Out-Host
    if ($Phase -eq 'List') { return }
    $wheelhouse = Join-Path $statePath 'wheelhouse'
    New-Item -ItemType Directory -Path $wheelhouse -Force | Out-Null
    $missing = @($wheels | Where-Object { -not (Test-Path -LiteralPath (Join-Path $wheelhouse $_.filename)) })
    if ($missing.Count -and $Phase -eq 'Build') { throw 'Run the Wheelhouse phase first.' }
    if ($missing.Count) {
        if ((Read-Host "Type DOWNLOAD to fetch $($missing.Count) displayed locked wheel(s)") -cne 'DOWNLOAD') {
            throw 'Download confirmation was declined.'
        }
        foreach ($wheel in $missing) {
            $destination = Join-Path $wheelhouse $wheel.filename
            $temporary = $destination + '.' + [guid]::NewGuid().ToString('N') + '.partial'
            Invoke-WebRequest -UseBasicParsing -MaximumRedirection 0 -Uri $wheel.url -OutFile $temporary
            if ((Get-FileHash -LiteralPath $temporary -Algorithm SHA256).Hash -ne $wheel.sha256) {
                throw "Downloaded checksum mismatch for $($wheel.filename). Preserved $temporary."
            }
            Move-Item -LiteralPath $temporary -Destination $destination
        }
    }
    foreach ($wheel in $wheels) {
        $path = Join-Path $wheelhouse $wheel.filename
        if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $wheel.sha256) {
            throw "Wheelhouse checksum mismatch for $($wheel.filename)."
        }
    }
    if ($Phase -eq 'Wheelhouse') { return }

    $docker = (Get-Command docker.exe -CommandType Application).Source
    $env:DOCKER_CONTEXT = 'default'
    if ((& $docker context show) -cne 'default' -or $LASTEXITCODE) {
        throw 'Docker CLI did not select the default context.'
    }
    if ((& $docker context inspect default --format '{{.Endpoints.docker.Host}}') -cne 'npipe:////./pipe/docker_engine' -or $LASTEXITCODE) {
        throw 'Docker default context does not identify the approved local Windows engine.'
    }
    $base = 'sha256:487991a7179f2430fb303c24ca963a6aa2ab58f789889a0d8d572f18f07c27fc'
    $baseTag = 'agentforge-af03-local:2.4.3'
    if ((& $docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' $baseTag) -cne "$base linux/amd64" -or $LASTEXITCODE) {
        throw 'The approved Linux amd64 base image must already exist locally.'
    }
    $run = Join-Path $statePath ('build-' + [guid]::NewGuid().ToString('N'))
    $context = Join-Path $run 'context'
    $buildWheels = Join-Path $context 'wheels'
    New-Item -ItemType Directory -Path $buildWheels -Force | Out-Null
    foreach ($wheel in $wheels) {
        $copied = Join-Path $buildWheels $wheel.filename
        Copy-Item -LiteralPath (Join-Path $wheelhouse $wheel.filename) -Destination $copied
        if ((Get-FileHash -LiteralPath $copied -Algorithm SHA256).Hash -ne $wheel.sha256) {
            throw "Build context checksum mismatch for $($wheel.filename)."
        }
    }
    $wheels | ForEach-Object { "$($_.name)==$($_.version) --hash=sha256:$($_.sha256)" } |
        Set-Content -Encoding Ascii -LiteralPath (Join-Path $context 'locked.txt')
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'verifier.Dockerfile') -Destination (Join-Path $context 'Dockerfile')
    $tag = 'agentforge-af04-verifier:' + (Split-Path -Leaf $run)
    & $docker buildx build --builder default --load --network none --pull=false --platform linux/amd64 --tag $tag --build-arg "AF04_BASE=$baseTag" $context
    if ($LASTEXITCODE) { throw "Offline build failed. Evidence directory $run" }
    $image = & $docker image inspect --format '{{.Id}}' $tag
    if ($LASTEXITCODE -or $image -cnotmatch '^sha256:[0-9a-f]{64}$') {
        throw 'Build did not resolve an exact local image ID.'
    }
    Set-Content -LiteralPath (Join-Path $run 'image-id.txt') -Encoding Ascii -Value $image
    $baseLayerJson = & $docker image inspect --format '{{json .RootFS.Layers}}' $base
    if ($LASTEXITCODE) { throw 'Unable to inspect the approved base layers.' }
    $imageLayerJson = & $docker image inspect --format '{{json .RootFS.Layers}}' $image
    if ($LASTEXITCODE) { throw 'Unable to inspect the verifier image layers.' }
    $baseLayers = ConvertFrom-Json -InputObject ($baseLayerJson -join "`n")
    $imageLayers = ConvertFrom-Json -InputObject ($imageLayerJson -join "`n")
    if (-not $baseLayers.Count -or $imageLayers.Count -le $baseLayers.Count) {
        throw 'Unable to confirm the build derives from the approved local base.'
    }
    for ($i = 0; $i -lt $baseLayers.Count; $i++) {
        if ($baseLayers[$i] -cne $imageLayers[$i]) { throw 'Verifier base layers differ from the approved image.' }
    }
    $env:AF04_BOUNDARY_IMAGE = $base
    $env:AF04_VERIFIER_IMAGE = $image
    $env:AF04_VERIFIER_PYTHON = '3.12.16'
    $env:AF04_VERIFIER_PYTEST = ($wheels | Where-Object name -eq 'pytest').version
    $env:AF04_VERIFIER_RUFF = ($wheels | Where-Object name -eq 'ruff').version
    $env:AF04_PROVISION_DOCKER = $docker
    $env:AF04_PROVISION_RUN = $run
    $probe = @'
import json, os
from pathlib import Path
from threading import Event
from agentforge.docker_backend import DockerBackend

root = Path(os.environ["AF04_PROVISION_RUN"])
state = root / "toolchain"
state.mkdir()
backend = DockerBackend(Path(os.environ["AF04_PROVISION_DOCKER"]), state)
image = os.environ["AF04_VERIFIER_IMAGE"]
code = (
    "import importlib.metadata as m,json,platform; "
    "print(json.dumps([platform.python_version(),m.version('pytest'),m.version('ruff')]))"
)
result = backend.run_offline(image, ("/usr/local/bin/python", "-IB", "-c", code), 15, 4096, Event())
if (result.status, result.exit_code, result.process_state) != ("EXITED", 0, "COMPLETED"):
    raise SystemExit(result.detail or "Offline tool version check failed")
observed = json.loads(result.stdout)
record = dict(image=image, base=os.environ["AF04_BOUNDARY_IMAGE"], actual=observed)
(root / "toolchain.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
print(json.dumps(record))
if observed != [os.environ[f"AF04_VERIFIER_{tool}"] for tool in ("PYTHON", "PYTEST", "RUFF")]:
    raise SystemExit("Toolchain differs from the approved versions")
'@
    $probe | uv run --offline --locked --no-sync python -I -
    if ($LASTEXITCODE) { throw "Toolchain check failed. Evidence directory $run" }
    uv run --offline --locked --no-sync pytest -q -p no:cacheprovider --basetemp (Join-Path $run 'fixtures') tests/test_isolated_verifier.py -k desktop_verifier
    if ($LASTEXITCODE) { throw "Verifier fixtures failed. Evidence directory $run" }
    Write-Output "Verifier fixtures passed. Evidence directory $run"
}
finally {
    [Environment]::SetEnvironmentVariable('DOCKER_CONTEXT', $priorDockerContext, 'Process')
    Pop-Location
}
