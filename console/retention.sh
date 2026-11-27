#!/usr/bin/env bash
# Hourly, from the host's crontab: the 24 h retention the automations can't do
# themselves. (They purge their own messages, send history, DM senders and
# log files; containers keep no logs at all.)
#
#   crontab: 7 * * * * <repo>/console/retention.sh
set -u
export PATH=/usr/local/bin:/usr/bin:/bin
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root" || exit 1

# Every image/file anyone sends you on Signal (groups included) lands here.
docker compose exec -T signal-cli find /home/.local/share/signal-cli/attachments -type f -mmin +1440 -delete

# Photos/files you send from Chats: the automation deletes each once sent, so
# anything here an hour on was never picked up (automation stopped).
for repo in "$root/telegram" "$root/signal"; do
  [ -d "$repo/control/files" ] && find "$repo/control/files" -mindepth 1 -mmin +60 -delete
done
