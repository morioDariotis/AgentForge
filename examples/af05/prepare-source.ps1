param(
    [Parameter(Mandatory=$true)]
    [string] $Parent,
    [ValidateSet('minimal','report')]
    [string] $Example = 'report'
)

$ErrorActionPreference = 'Stop'
$directory = if ($Example -eq 'minimal') { 'AF05-minimal-source' } else { 'AF05-report-source' }
$root = Join-Path (Resolve-Path -LiteralPath $Parent).Path $directory
if (Test-Path -LiteralPath $root) { throw "The disposable source already exists: $root" }
New-Item -ItemType Directory -Path $root | Out-Null
git -C $root init -b pilot --template=
if ($LASTEXITCODE) { throw 'Git init failed.' }
[IO.File]::WriteAllBytes((Join-Path $root 'README.md'), [Text.Encoding]::UTF8.GetBytes("# AgentForge AF05 sample source`n"))
git -C $root -c core.autocrlf=false add -- README.md
if ($LASTEXITCODE) { throw 'Git add failed.' }
$originalAuthorDate = $env:GIT_AUTHOR_DATE
$originalCommitterDate = $env:GIT_COMMITTER_DATE
try {
    $env:GIT_AUTHOR_DATE = '2025-01-01T00:00:00+00:00'
    $env:GIT_COMMITTER_DATE = $env:GIT_AUTHOR_DATE
    git -C $root -c 'user.name=AgentForge Example' -c 'user.email=example@agentforge.local' -c commit.gpgsign=false commit -m 'AF05 example baseline'
    if ($LASTEXITCODE) { throw 'Git commit failed.' }
} finally {
    $env:GIT_AUTHOR_DATE = $originalAuthorDate
    $env:GIT_COMMITTER_DATE = $originalCommitterDate
}
$head = git -C $root rev-parse HEAD
if ($LASTEXITCODE -or $head -ne 'da78fc0d4c5ae4c392470cc6a34fb3485c9cc603') {
    throw "Source baseline differs from the package pin: $head"
}
Write-Output $root
