#!/usr/bin/env bash
# CloudChecker launcher: creates .venv and installs dependencies on first run.
set -euo pipefail

cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3}"
VENV_PY=".venv/bin/python"

if [ ! -x "$VENV_PY" ]; then
    echo "Creating virtual environment (.venv)..."
    "$PYTHON" -m venv .venv
fi

if ! "$VENV_PY" -c "import aiohttp, rich" >/dev/null 2>&1; then
    echo "Installing dependencies..."
    "$VENV_PY" -m pip install --quiet --disable-pip-version-check -r requirements.txt
fi

exec "$VENV_PY" checker.py "$@"
