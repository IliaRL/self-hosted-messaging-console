#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────────────────────
# start_automation.sh
#
# Wrapper launched by launchd (com.signal-automation.plist) on the Mac, or by
# pm2 on the VPS. Waits for the Docker daemon to be reachable before handing
# off to the Python scheduler — so the service survives a reboot or Docker
# restart without thrashing in a crash-restart loop.
#
# Probes `docker info` rather than a hardcoded socket path: on macOS this goes
# through OrbStack's docker context, on Linux through the standard
# /var/run/docker.sock — same check works unmodified on both. (A previous
# version hardcoded ~/.orbstack/run/docker.sock, which doesn't exist on Linux
# and caused this wrapper to loop forever on the VPS.)
#
# After the daemon answers, main.py itself retries the HTTP health check
# in a loop, so no additional waiting is needed here.
# ──────────────────────────────────────────────────────────────────────────────

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON="$SCRIPT_DIR/.venv/bin/python3"
POLL_INTERVAL=10   # seconds between docker-daemon readiness checks

log() { echo "$(date '+%Y-%m-%d %H:%M:%S')  [start_automation] $*"; }

# ── Load secrets from .env (single source of truth) ───────────────────────────
# main.py does not auto-load .env. Locally, launchd's plist injects these vars
# directly; under pm2 (VPS) nothing else supplies them, so source .env here too
# (harmless locally — same values, just supplied twice).
if [ -f "$SCRIPT_DIR/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    . "$SCRIPT_DIR/.env"
    set +a
    log "Loaded environment from .env."
else
    log "WARNING: no .env found at $SCRIPT_DIR/.env — relying on inherited env."
fi

# ── 1. Wait for the Docker daemon to be reachable ─────────────────────────────
log "Waiting for Docker daemon..."
until docker info >/dev/null 2>&1; do
    sleep "${POLL_INTERVAL}"
done
log "Docker daemon is ready."

# ── 2. Hand off to Python (exec replaces this shell — no wrapper overhead) ────
log "Launching Signal automation scheduler..."
exec "$PYTHON" "$SCRIPT_DIR/main.py" --config "$SCRIPT_DIR/config.json"
