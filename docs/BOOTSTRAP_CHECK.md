# Bootstrap verification (2026-12-06)

Executed in generation environment (Linux, Python 3.13.5):
- `PYTHONPATH=src python -m agentforge validate`: VALID, 5 milestones / 21 tasks.
- `PYTHONPATH=src python -m agentforge plan`: all 21 tasks listed in topological order, PLANNED.
- `PYTHONPATH=src python -m pytest -q`: 8 passed.
- `PYTHONPATH=src python -m agentforge doctor`: read-only executable discovery.

Not tested: clean `uv sync`, Windows/Python 3.12, live Ollama/OpenCode/Codex, OAuth, actual sandbox, GitHub, GUI or scheduler. No uv.lock generated; AF00.01 must resolve and commit it in target environment. No Git history bundled, no credentials. These are seed checks, not AF00 acceptance.
