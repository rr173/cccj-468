#!/usr/bin/env bash
# Reproducible guarantee-account / guaranteed-reservation demo over HTTP.
#
#   ./scripts/run_guarantee_demo.sh                  # run the full asserted scenario once
#   KEEP_SERVER=1 ./scripts/run_guarantee_demo.sh    # keep the demo server alive afterwards
#   PORT=8020 ./scripts/run_guarantee_demo.sh
#   DB_PATH=/tmp/guarantee.db ./scripts/run_guarantee_demo.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DB_PATH="${DB_PATH:-$ROOT/data/guarantee_demo.db}"
PORT="${PORT:-8013}"

mkdir -p "$ROOT/data"
ARGS=(--db "$DB_PATH" --port "$PORT" --host 127.0.0.1)
if [[ "${KEEP_SERVER:-0}" != "1" ]]; then
  ARGS+=(--once)
fi

PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" exec python3 "$ROOT/examples/guarantee_http_demo.py" "${ARGS[@]}"
