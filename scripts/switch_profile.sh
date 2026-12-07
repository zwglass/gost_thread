#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="${ROOT_DIR}/src${PYTHONPATH:+:${PYTHONPATH}}"

if [[ -n "${GOST_THREAD_PYTHON:-}" ]]; then
  PYTHON_BIN="${GOST_THREAD_PYTHON}"
elif [[ -x "${ROOT_DIR}/.venv/bin/python" ]]; then
  PYTHON_BIN="${ROOT_DIR}/.venv/bin/python"
else
  PYTHON_BIN=""
fi

if [[ -n "${PYTHON_BIN}" ]]; then
  exec "${PYTHON_BIN}" -m gost_thread.base_apis.baseapi_switch_profile "$@"
fi

if command -v uv >/dev/null 2>&1; then
  exec uv run --project "${ROOT_DIR}" python -m \
    gost_thread.base_apis.baseapi_switch_profile "$@"
fi

exec python3 -m gost_thread.base_apis.baseapi_switch_profile "$@"
