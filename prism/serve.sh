#!/usr/bin/env bash
# Rebuild the ledger from ~/.tokenburn and serve it on http://localhost:${PORT:-5191}
# Pass --scan to first ingest fresh logs for the last 35 days via tokencounter.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ "${1:-}" == "--scan" ]]; then
  TC="$(command -v tokencounter || echo .venv/bin/tokencounter)"
  "$TC" report --from "$(date -v-35d +%F 2>/dev/null || date -d '-35 days' +%F)" --to "$(date +%F)" >/dev/null
fi
python3 prism/build_data.py
exec python3 -m http.server "${PORT:-5191}" --bind 127.0.0.1 -d prism
