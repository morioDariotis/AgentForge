# Bootstrap verification (2026-12-06)

Executed in generation environment (Linux, Python 3.13.5):
- `PYTHONPATH=src python -m agentforge validate`: VALID, 5 milestones / 21 tasks.
- `PYTHONPATH=src python -m agentforge plan`: all 21 tasks listed in topological order, PLANNED.
- `PYTHONPATH=src python -m pytest -q`: 8 passed.
- `PYTHONPATH=src python -m agentforge doctor`: read-only executable discovery.

The generation run did not cover a clean `uv sync`, Windows/Python 3.12, live Ollama/OpenCode/Codex, OAuth, sandbox enforcement, GitHub, GUI, or scheduling. The repository now tracks `uv.lock`. The checks above describe the original seed run.

## Reproduce the bootstrap on Windows

From the repository root in PowerShell, use Git, uv, and an installed CPython 3.12 interpreter. Use a fresh project environment so an existing `.venv` can keep its own Python version. For an offline run, point uv at a writable cache that already contains the required packages and build dependencies.

```powershell
$env:UV_PROJECT_ENVIRONMENT = Join-Path $PWD ('.venv/af0001-' + [guid]::NewGuid().ToString('N'))
$env:UV_CACHE_DIR = Join-Path $PWD '.venv/af0001-cache'
$env:UV_OFFLINE = '1'
$env:UV_PYTHON_DOWNLOADS = 'never'

uv sync --locked --extra dev --python 3.12
uv run --no-sync python --version
uv run --no-sync af doctor
uv run --no-sync af validate
uv run --no-sync pytest -q
```

Continue after sync succeeds. The version check should report Python 3.12.x. `--locked` requires the checked-in lockfile to match the project, and `--no-sync` runs each check against the environment just installed. If the offline cache lacks packages, arrange approved access to the locked dependencies before retrying.

`af doctor` reports Python compatibility and executable paths found on PATH. A `null` path means discovery found no executable for that name. Tool versions, health, and authentication require separate checks. The bootstrap commands produce evidence for independent review.
