#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────────────────────
# start_automation.sh
#
# Wrapper launched by launchd (com.telegram-automation.plist).
#
# Unlike the Signal project, there is NO local Docker/OrbStack container to wait
# for — Telegram is a remote API. So this wrapper only waits until basic network
# connectivity is up (helpful right after a reboot, before Wi-Fi associates),
# then exec's into the Python scheduler. main.py itself then retries the
# Telegram connection in a loop, so the two-layer self-heal is preserved:
#   layer 1 (here)      — wait for the network interface to be reachable
#   layer 2 (main.py)   — retry the Telegram MTProto connection every 10s
# ──────────────────────────────────────────────────────────────────────────────

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON="$SCRIPT_DIR/.venv/bin/python3"
POLL_INTERVAL=10

log() { echo "$(date '+%Y-%m-%d %H:%M:%S')  [start_automation] $*"; }

# ── Load secrets from .env (single source of truth) ───────────────────────────
# main.py does not auto-load .env, so we export it here before exec. This keeps
# credentials out of the plist entirely (the plist only carries non-secret bits).
if [ -f "$SCRIPT_DIR/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    . "$SCRIPT_DIR/.env"
    set +a
    log "Loaded environment from .env."
else
    log "WARNING: no .env found at $SCRIPT_DIR/.env — relying on inherited env."
fi

# ── Wait for network reachability ─────────────────────────────────────────────
# Portable TCP reachability check (works on macOS and Linux; does not rely on
# ICMP, which cloud firewalls commonly block). We open a TCP connection to
# api.telegram.org:443. Python, not bash's /dev/tcp: that has no time limit and
# stalled ~100 s on an IPv6 connect that got no reply. The 5 s limit is per
# address, so a dead IPv6 route still falls through to IPv4 (`timeout 5` around
# bash wouldn't). Capped so it can never hang forever: main.py retries the MTProto
# connection on its own (layer 2), so if the network is merely slow we proceed
# and let Python self-heal.
log "Waiting for network connectivity…"
_net_attempts=0
until "$PYTHON" -c 'import socket; socket.create_connection(("api.telegram.org", 443), 5).close()' 2>/dev/null; do
    _net_attempts=$((_net_attempts + 1))
    if [ "${_net_attempts}" -ge 30 ]; then
        log "Network still unconfirmed after ~$((_net_attempts * POLL_INTERVAL))s; proceeding (main.py will retry)."
        break
    fi
    sleep "${POLL_INTERVAL}"
done
log "Network is reachable."

# ── Hand off to Python (exec replaces this shell) ─────────────────────────────
# Run from the repo root so relative paths in config/main.py resolve inside
# ~/telegram-automation (logs/telegram.session, logs/activity.db, etc.) even
# when the supervisor starts us with a different cwd (e.g. pm2 from $HOME).
cd "$SCRIPT_DIR"
log "Launching Telegram automation scheduler…"
exec "$PYTHON" "$SCRIPT_DIR/main.py" --config "$SCRIPT_DIR/config.json"
