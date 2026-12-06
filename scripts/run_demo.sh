#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DB_PATH="${1:-$ROOT/data/weight_lab_demo.db}"
PORT="${PORT:-8000}"

python3 "$ROOT/examples/seed_demo.py" "$DB_PATH"
echo
echo "Starting Weight Lab API on http://127.0.0.1:${PORT}"
PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m weight_lab.cli serve \
  --db "$DB_PATH" --host 127.0.0.1 --port "$PORT"
