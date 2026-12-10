#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="${ROOT_DIR}/src${PYTHONPATH:+:${PYTHONPATH}}"

if [[ -x "${ROOT_DIR}/.venv/bin/python" ]]; then
  exec "${ROOT_DIR}/.venv/bin/python" -m gost_thread services install "$@"
fi
if command -v uv >/dev/null 2>&1; then
  exec uv run --project "${ROOT_DIR}" python -m \
    gost_thread services install "$@"
fi
exec python3 -m gost_thread services install "$@"
