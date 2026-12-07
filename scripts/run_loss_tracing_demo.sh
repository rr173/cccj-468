#!/usr/bin/env bash
# Reproducible cross-campus loss-tracing demo over HTTP.
#
#   ./scripts/run_loss_tracing_demo.sh            # run the full asserted scenario once
#   KEEP_SERVER=1 ./scripts/run_loss_tracing_demo.sh  # keep the demo server alive afterwards
#   PORT=8020 ./scripts/run_loss_tracing_demo.sh
#   DB_PATH=/tmp/loss.db ./scripts/run_loss_tracing_demo.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DB_PATH="${DB_PATH:-$ROOT/data/loss_tracing_demo.db}"
PORT="${PORT:-8012}"

mkdir -p "$ROOT/data"
ARGS=(--db "$DB_PATH" --port "$PORT" --host 127.0.0.1)
if [[ "${KEEP_SERVER:-0}" != "1" ]]; then
  ARGS+=(--once)
fi

PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" exec python3 "$ROOT/examples/loss_tracing_http_demo.py" "${ARGS[@]}"
