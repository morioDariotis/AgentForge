# Run a local AF05 development package

AF05 uses the reviewed Desktop environment settings for local Git, Docker, the immutable coding and verifier images, and the ordered Ollama model chain. Before a live experiment, review those settings and the complete package, including every Python file under `verification/`. The trusted tests run offline inside the approved Docker verifier. Its reviewed subprocess contract applies to this example. The current same-container boundary does not support arbitrary hostile Python.

## Validate and preview the report pipeline

From the reviewed AgentForge checkout on Windows PowerShell, use an existing offline lock cache and a new disposable source repository. The following setup initializes the fixture without running model or package code. A convenience script, `examples/af05/prepare-source.ps1`, is available where local script policy already permits it.

```powershell
$env:PYTHONPATH = $null
uv sync --offline --locked --extra dev --extra core --extra gui --python 3.12
if ($LASTEXITCODE) { throw 'Locked environment unavailable' }
$PilotParent = Join-Path $env:LOCALAPPDATA 'AgentForge/AF05Live'
New-Item -ItemType Directory -Force -Path $PilotParent | Out-Null
$Source = Join-Path $PilotParent 'AF05-report-source'
if (Test-Path -LiteralPath $Source) { throw "Choose a fresh pilot parent. Source already exists." }
New-Item -ItemType Directory -Path $Source | Out-Null
git -C $Source init -b pilot --template=
if ($LASTEXITCODE) { throw 'Git init failed' }
[IO.File]::WriteAllBytes((Join-Path $Source 'README.md'), [Text.Encoding]::UTF8.GetBytes("# AgentForge AF05 sample source`n"))
git -C $Source -c core.autocrlf=false add -- README.md
if ($LASTEXITCODE) { throw 'Git add failed' }
$PreviousAuthorDate = $env:GIT_AUTHOR_DATE
$PreviousCommitterDate = $env:GIT_COMMITTER_DATE
try {
    $env:GIT_AUTHOR_DATE = '2025-01-01T00:00:00+00:00'
    $env:GIT_COMMITTER_DATE = $env:GIT_AUTHOR_DATE
    git -C $Source -c 'user.name=AgentForge Example' -c 'user.email=example@agentforge.local' -c commit.gpgsign=false commit -m 'AF05 example baseline'
    if ($LASTEXITCODE) { throw 'Git commit failed' }
} finally {
    $env:GIT_AUTHOR_DATE = $PreviousAuthorDate
    $env:GIT_COMMITTER_DATE = $PreviousCommitterDate
}
if ((git -C $Source rev-parse HEAD) -ne 'da78fc0d4c5ae4c392470cc6a34fb3485c9cc603') {
    throw 'The source commit does not match the reviewed example'
}
$Package = (Resolve-Path -LiteralPath '.\examples\af05\report-pipeline').Path
uv run --offline --locked --no-sync af package validate $Package
if ($LASTEXITCODE) { throw 'Package validation failed' }
uv run --offline --locked --no-sync af run --repo $Source --package $Package --strategy local-balanced --max-hours 2 --attempt-seconds 180 --preview-only
```

The report pipeline develops five Python modules covering domain records, validation, metrics, rendering and the public API. The package pins the fixture commit `da78fc0d4c5ae4c392470cc6a34fb3485c9cc603`. For an approved two-model live run, review the actual available models and choose their order in Desktop Settings. The initial local model may use two implementation attempts and the second one may use one. Use the already approved OpenCode coding image and offline pytest/Ruff verifier image. The preview discovers exact model digests and performs read-only local discovery and offline verifier toolchain checks.

## Authorize a separate live run

After separate operator consent for inference, run the following command in an interactive terminal. Inspect the new preview and type its full approval digest once. The runner asks no questions between tasks.

```powershell
uv run --offline --locked --no-sync af run --repo $Source --package $Package --strategy local-balanced --max-hours 2 --attempt-seconds 180 --attempts 2,1 --unattended
```

The default strategy uses the reviewed settings chain. Omit `--attempts` to use two implementation attempts for its first model and one per remaining model. The report includes the exact staging repository, result branch and patch. A verified run creates no remote ref and does not update the source checkout. A separate human decision is needed for product acceptance.

## Inspect or stop a session

```powershell
uv run --offline --locked --no-sync af session status $SessionId
uv run --offline --locked --no-sync af session report $SessionId
uv run --offline --locked --no-sync af session cancel $SessionId
uv run --offline --locked --no-sync af session resume $SessionId
```

Set `$SessionId` to the 32-character ID printed by the run. The default control directory is `%LOCALAPPDATA%/AgentForge/AF05`. If a run used `--state`, pass the same option immediately after `session`. Ctrl-C or the cancellation command requests cooperative shutdown. Watch for a settled status. Closing the terminal or force-killing the controller can leave an interrupted owner. Resume reuses an exact unconsumed prepared attempt where possible and never replays verified tasks. It stops if container or upstream termination cannot be established. A PC sleep uses the original wall-clock deadline, and there is no automatic operating-system restart recovery. Docker or Ollama failure stops the session without model escalation. Uncertain upstream execution requires independent reconciliation.

For another repository, create a draft package directory, review its fixtures, and seal it once against the intended clean checkout. Use `af package seal PATH --source REPO --id ID --name NAME` and `af package schema` for JSON schemas. Do not copy sample digests onto edited files. [External architect authoring guide](AF05-package.md)

Run real-repository sealing and preview from the Windows account that owns the source checkout. Keep Git ownership checks enabled. AF06.1a permits only the reviewed root text and line-ending rules. The importer keeps the attribute file protected and reproduces the exact Git tree from its committed blobs. [Supported rules](AF05-package.md) · [Quidditch Manager operator commands](reports/AF06.1b.md#operator-commands)
