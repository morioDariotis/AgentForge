@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv-operator\Scripts\pythonw.exe" (
    echo AgentForge needs the prepared .venv-operator environment.
    pause
    exit /b 1
)
set "PYTHONPATH="
start "" ".venv-operator\Scripts\pythonw.exe" -m agentforge gui
