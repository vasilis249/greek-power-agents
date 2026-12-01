#!/bin/bash
# Double-click this file (macOS) to start Greek Power Agents in your browser.
# The first start creates the Python environment and installs everything (a few minutes).
cd "$(dirname "$0")" || exit 1
if [ ! -x .venv/bin/python ]; then
  echo "First start: setting up (needs Python 3.11 or newer)..."
  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt || { echo "Setup failed."; read -r; exit 1; }
fi
.venv/bin/python -m orchestrator.web
