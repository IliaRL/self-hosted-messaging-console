#!/bin/bash
# Runs an automation's processes and obeys the console's requests, so the
# console never needs the Docker socket (which would be root on the host).
#
#   supervise.sh "python main.py --config config.json" ["python other.py"]
#
# In control/supervisor/ (shared with the console through the folder mount):
#   paused   the console asked for Stop: keep everything stopped
#   restart  the console asked for Restart: stop, start, delete this file
#   state    "running" or "stopped", written here
#   started  a counter bumped on every start, so a restart can be confirmed
#   alive    touched every few seconds; a stale one means this loop is gone
set -u
d=control/supervisor
mkdir -p "$d"
pids=""
starts=0

stop() {
  [ -z "$pids" ] && { echo stopped > "$d/state"; return; }
  kill $pids 2>/dev/null
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    alive=""
    for p in $pids; do kill -0 "$p" 2>/dev/null && alive=1; done
    [ -z "$alive" ] && break
    sleep 1
  done
  kill -9 $pids 2>/dev/null
  wait $pids 2>/dev/null
  pids=""
  echo stopped > "$d/state"
}

start() {
  for cmd in "$@"; do
    sh -c "exec $cmd" &
    pids="$pids $!"
  done
  starts=$((starts + 1))
  echo "$starts" > "$d/started"
  echo running > "$d/state"
}

trap 'stop; exit 0' TERM INT
echo stopped > "$d/state"
while :; do
  touch "$d/alive"
  if [ -e "$d/restart" ]; then
    rm -f "$d/restart"
    stop
  fi
  if [ -e "$d/paused" ]; then
    stop
  elif [ -z "$pids" ]; then
    start "$@"
  else
    for p in $pids; do
      if ! kill -0 "$p" 2>/dev/null; then
        # One process died: restart the set, after a pause so a crash loop
        # (no login yet, signal-cli still starting) doesn't spin.
        stop
        sleep 10
        break
      fi
    done
  fi
  sleep 2
done
