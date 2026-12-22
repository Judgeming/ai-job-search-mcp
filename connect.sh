#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$REPO_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"
VENV_BIN="$VENV_DIR/bin/ai-job-search-mcp"

if [[ "${AI_JOB_SEARCH_REINSTALL:-0}" != "1" && -x "$VENV_PY" ]]; then
  if "$VENV_PY" -c "import ai_job_search_mcp, mcp, pypdf, pypdfium2, PIL, yaml, starlette, uvicorn" >/dev/null 2>&1; then
    if [[ -x "$VENV_BIN" ]]; then
      exec "$VENV_BIN" "$@"
    fi
    exec "$VENV_PY" -m ai_job_search_mcp "$@"
  fi
fi

if command -v uv >/dev/null 2>&1; then
  if [[ ! -x "$VENV_PY" ]]; then
    uv venv "$VENV_DIR" >&2
  fi
  uv pip install --python "$VENV_PY" -e "$REPO_DIR" >&2
else
  if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: Python 3.11 or newer (or uv) is required to run connect." >&2
    exit 1
  fi
  if ! python3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1; then
    echo "ERROR: Python 3.11 or newer is required." >&2
    exit 1
  fi
  if [[ ! -x "$VENV_PY" ]]; then
    python3 -m venv "$VENV_DIR" >&2
  fi
  "$VENV_PY" -m pip install -e "$REPO_DIR" >&2
fi

if [[ -x "$VENV_BIN" ]]; then
  exec "$VENV_BIN" "$@"
fi
exec "$VENV_PY" -m ai_job_search_mcp "$@"
