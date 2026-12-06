# Bootstrap verification (2026-12-06)

Executed in generation environment (Linux, Python 3.13.5):
- `PYTHONPATH=src python -m agentforge validate`: VALID, 5 milestones / 21 tasks.
- `PYTHONPATH=src python -m agentforge plan`: all 21 tasks listed in topological order, PLANNED.
- `PYTHONPATH=src python -m pytest -q`: 8 passed.
- `PYTHONPATH=src python -m agentforge doctor`: read-only executable discovery.

The generation run did not cover a clean `uv sync`, Windows/Python 3.12, live Ollama/OpenCode/Codex, OAuth, sandbox enforcement, GitHub, GUI, or scheduling. The repository now tracks `uv.lock`. The checks above describe the original seed run.

## Reproduce the bootstrap on Windows

From the repository root in a fresh PowerShell session, use Git, uv, and an installed CPython 3.12 interpreter. Use a fresh project environment and a writable cache already populated with the locked packages and build dependencies.

```powershell
$afRun = Join-Path $PWD ('.venv/af-verify-' + [guid]::NewGuid().ToString('N'))
$afTemp = (New-Item -ItemType Directory -Path (Join-Path $afRun 'tmp') -Force -ErrorAction Stop).FullName
$env:UV_PROJECT_ENVIRONMENT = Join-Path $afRun 'env'
$env:UV_CACHE_DIR = Join-Path $PWD '.venv/af0001-cache'
$env:UV_OFFLINE = '1'
$env:UV_PYTHON_DOWNLOADS = 'never'
$env:PYTHONPATH = $null
$env:TEMP = $afTemp
$env:TMP = $afTemp
$afPytestCache = (Join-Path $afRun 'pytest-cache').Replace('\', '/')
$env:PYTEST_ADDOPTS = '-o "cache_dir=' + $afPytestCache + '"'

$afCommands = @(
    'sync --locked --extra dev --python 3.12'
    'run --no-sync python --version'
    'run --no-sync af doctor'
    'run --no-sync af validate'
    'run --no-sync pytest -q'
    'run --no-sync ruff check src tests'
)
foreach ($afCommand in $afCommands) {
    $afArgs = $afCommand.Split(' ')
    uv @afArgs
    if ($LASTEXITCODE -ne 0) { throw "uv $afCommand exited $LASTEXITCODE" }
}
```

The version check should report Python 3.12.x. `--locked` requires the checked-in lockfile to match the project, and `--no-sync` runs each check against the environment just installed. The workspace-local temp and pytest cache paths keep fixtures and cache writes in the disposable run directory while the full suite runs. Adjust `UV_CACHE_DIR` if the populated cache lives elsewhere. If the cache lacks packages, arrange approved access to the locked dependencies before retrying with `UV_OFFLINE=0`.

`af doctor` reports Python compatibility and executable paths found on PATH. A `null` path means discovery found no executable for that name. Tool versions, health, and authentication require separate checks. The bootstrap commands produce evidence for independent review.
