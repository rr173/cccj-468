#!/usr/bin/env bash
# Reproducible cross-campus borrowing demo over HTTP.
#
#   ./scripts/run_cross_campus_demo.sh            # run the full asserted scenario once
#   KEEP_SERVER=1 ./scripts/run_cross_campus_demo.sh  # keep the demo server alive afterwards
#   PORT=8020 ./scripts/run_cross_campus_demo.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DB_PATH="${DB_PATH:-$ROOT/data/cross_campus_demo.db}"
PORT="${PORT:-8011}"

mkdir -p "$ROOT/data"
ARGS=(--db "$DB_PATH" --port "$PORT" --host 127.0.0.1)
if [[ "${KEEP_SERVER:-0}" != "1" ]]; then
  ARGS+=(--once)
fi

PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" exec python3 "$ROOT/examples/cross_campus_http_demo.py" "${ARGS[@]}"
