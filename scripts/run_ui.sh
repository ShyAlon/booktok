#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_STREAMLIT="${ROOT_DIR}/.venv/bin/streamlit"
APP_PATH="${ROOT_DIR}/ui/app.py"

HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8502}"

if [[ ! -x "${VENV_STREAMLIT}" ]]; then
  echo "[ERROR] Missing ${VENV_STREAMLIT}. Create env and install deps first:"
  echo "  python3 -m venv .venv && .venv/bin/pip install -e '.[dev,ai]'"
  exit 1
fi

if [[ ! -f "${APP_PATH}" ]]; then
  echo "[ERROR] Streamlit app not found at ${APP_PATH}"
  exit 1
fi

cd "${ROOT_DIR}"
echo "[INFO] Starting Lumina UI on http://${HOST}:${PORT}"
PYTHONPATH=src "${VENV_STREAMLIT}" run "${APP_PATH}" --server.address "${HOST}" --server.port "${PORT}"
