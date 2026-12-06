#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
.venv/bin/python -m backend.cli migrate
exec .venv/bin/python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 \
  --workers 1 --ws-max-size 393216 --ws-max-queue 2 --timeout-graceful-shutdown 5 \
  --proxy-headers --forwarded-allow-ips 127.0.0.1 --no-access-log
