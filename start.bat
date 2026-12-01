@echo off
rem Double-click this file (Windows) to start Greek Power Agents in your browser.
rem The first start creates the Python environment and installs everything (a few minutes).
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo First start: setting up, needs Python 3.11 or newer...
  python -m venv .venv || goto :failed
  .venv\Scripts\pip install -r requirements.txt || goto :failed
)
.venv\Scripts\python -m orchestrator.web
pause
exit /b 0
:failed
echo Setup failed.
pause
exit /b 1
