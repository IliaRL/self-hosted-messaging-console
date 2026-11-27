#!/usr/bin/env bash
# Messaging console — loopback only, no auth by design.
set -euo pipefail
cd "$(dirname "$0")"
# no access log: it would record the phone's tailnet IP and every page it opened
exec uv run uvicorn console.app:app --host 127.0.0.1 --port 8765 --no-access-log "$@"
