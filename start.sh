#!/usr/bin/env bash
set -euo pipefail
ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="$ROOT/backend/.venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
  if ! command -v uv >/dev/null 2>&1; then
    echo '缺少 uv，请先安装 uv，再运行此脚本。' >&2
    exit 1
  fi
  uv sync --project "$ROOT/backend" --frozen
fi
exec "$PYTHON" "$ROOT/scripts/dev_services.py" "$@"
