#!/usr/bin/env bash
# Hourly: the 24 h retention the automations can't do themselves.
# (They purge their own messages, send history, DM senders and log files.)
#
#   crontab: 7 * * * * <repo>/console/retention.sh
set -u
export PATH=/usr/local/bin:/usr/bin:/bin
root="$(cd "$(dirname "$0")/.." && pwd)"

# Every image/file anyone sends you on Signal (groups included) lands here.
docker exec signal-api find /home/.local/share/signal-cli/attachments -type f -mmin +1440 -delete

# Photos/files you send from Chats: the automation deletes each once sent, so
# anything here an hour on was never picked up (automation stopped).
for repo in "$root/telegram" "$root/signal"; do
  [ -d "$repo/control/files" ] && find "$repo/control/files" -mindepth 1 -mmin +60 -delete
done

# pm2 keeps its own copy of each app's output. Wiping it once a day means no
# line is older than 24 h; the console's log view refills from new output.
if [ "$(date +%H)" = "04" ]; then
  for app in telegram-automation signal-automation signal-automation-monitor messaging-console; do
    pm2 flush "$app" >/dev/null
  done
fi
