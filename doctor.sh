#!/usr/bin/env bash
# Proves the server is locked down instead of asking you to trust it.
# Run from the repo, any time:  sudo ./doctor.sh
# PASS = as it should be. FAIL = a way in, fix it (exit code 1). WARN = not
# insecure, but something isn't finished or isn't running.
set -uo pipefail
cd "$(dirname "$0")" || exit 2

fails=0 warns=0
pass() { printf '\033[32mPASS\033[0m %s\n' "$*"; }
fail() { printf '\033[31mFAIL\033[0m %s\n' "$*"; fails=$((fails + 1)); }
warn() { printf '\033[33mWARN\033[0m %s\n' "$*"; warns=$((warns + 1)); }
head_() { printf '\n\033[1m%s\033[0m\n' "$*"; }
# One key from .env, never the whole file (it holds your account secrets).
envval() { sed -n "s/^$1=//p" .env 2>/dev/null | tail -n1; }

[ "$(id -u)" = 0 ] || { echo "Run it with sudo: sudo ./doctor.sh"; exit 2; }
for tool in jq ss ufw docker; do command -v "$tool" >/dev/null || { echo "$tool is missing (bootstrap.sh installs it)."; exit 2; }; done
UID_=$(envval APP_UID); UID_=${UID_:-1000}

head_ "Firewall"
fw=$(ufw status verbose 2>/dev/null)
ufw_ok=0
if grep -q '^Status: active' <<<"$fw" && grep -q 'deny (incoming)' <<<"$fw"; then
  pass "ufw is on and drops inbound traffic by default"; ufw_ok=1
else
  fail "ufw is off or lets traffic in by default (sudo ufw default deny incoming && sudo ufw enable)"
fi
others=$(sed -n '/^--/,$p' <<<"$fw" | tail -n +2 | grep -v 'on tailscale0' | grep -v '^[[:space:]]*$')
if [ -z "$others" ]; then pass "the only thing the firewall lets in is Tailscale"
else fail "firewall rules besides tailscale0:"; sed 's/^/       /' <<<"$others"; ufw_ok=0; fi

head_ "Listening ports"
public="" docker_pub=""
while read -r addr users; do
  [ -n "$addr" ] || continue
  ip=${addr%:*}; ip=${ip#[}; ip=${ip%]}; ip=${ip%%\%*}
  case "$ip" in 127.*|::1|::ffff:127.*|fd7a:115c:a1e0:*) continue ;; esac   # loopback, tailnet v6
  if [[ $ip =~ ^100\.([0-9]+)\. ]] && ((BASH_REMATCH[1] >= 64 && BASH_REMATCH[1] <= 127)); then continue; fi  # tailnet v4
  name=$(sed -n 's/.*(("\([^"]*\)".*/\1/p' <<<"$users")
  if [ "$name" = docker-proxy ]; then docker_pub+=" $addr"; else public+=" $addr(${name:-?})"; fi
done < <(ss -Htlnp | awk '{print $4, $6}')
# Docker writes its own iptables rules, so a published port skips ufw entirely.
if [ -z "$docker_pub" ]; then pass "no container port is published beyond 127.0.0.1"
else fail "Docker publishes$docker_pub to the network, past the firewall (bind it to 127.0.0.1)"; fi
if [ -z "$public" ]; then pass "nothing else listens on a public address"
elif [ "$ufw_ok" = 1 ]; then pass "listening on all addresses, closed by the firewall:$public"
else fail "listening on a public address with no firewall in front:$public"; fi

head_ "SSH and updates"
if command -v sshd >/dev/null; then
  mkdir -p /run/sshd
  sshd_t=$(sshd -T 2>/dev/null)
  for kv in "passwordauthentication no" "kbdinteractiveauthentication no" "permitrootlogin no"; do
    if grep -qx "$kv" <<<"$sshd_t"; then pass "sshd: $kv"; else fail "sshd: want '$kv' (bootstrap.sh sets it)"; fi
  done
else
  warn "no SSH server found; skipped"
fi
if apt-config dump 2>/dev/null | grep -q 'APT::Periodic::Unattended-Upgrade "1"'; then pass "security updates install automatically"
else fail "automatic security updates are off (apt install unattended-upgrades; bootstrap.sh turns them on)"; fi

head_ "Secrets"
if [ -f .env ]; then
  if [ "$(stat -c '%a %u' .env)" = "600 $UID_" ]; then pass ".env is 600 and yours"
  else fail ".env is $(stat -c '%a, owner %u' .env); want 600, owner $UID_ (chmod 600 .env)"; fi
else
  fail "no .env (cp .env.example .env && chmod 600 .env)"
fi
for d in secrets secrets/telegram data/console; do
  if [ ! -d "$d" ]; then warn "$d doesn't exist yet"
  elif [ "$(stat -c '%a %u' "$d")" = "700 $UID_" ]; then pass "$d/ is 700 and yours"
  else fail "$d/ is $(stat -c '%a, owner %u' "$d"); want 700, owner $UID_"; fi
done
loose=$(find secrets data/console -type f -perm /007 2>/dev/null)
if [ -z "$loose" ]; then pass "no secret file is readable by other users"
else fail "readable by other users (chmod 600 them):"; sed 's/^/       /' <<<"$loose"; fi

# The stack's own container for a service (not a `docker compose run` one), found
# by label so a broken .env doesn't stop the check.
cid() {
  docker ps -q --filter label=com.docker.compose.project=messaging-console \
    --filter "label=com.docker.compose.service=$1" --filter label=com.docker.compose.oneoff=False | head -n1
}

head_ "Console"
c=$(cid console)
auth=$(envval CONSOLE_AUTH); rp=$(envval CONSOLE_RP_ID)
if [ -n "$c" ]; then
  cenv=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$c")
  auth=$(sed -n 's/^CONSOLE_AUTH=//p' <<<"$cenv"); rp=$(sed -n 's/^CONSOLE_RP_ID=//p' <<<"$cenv")
  grep -q '^CONSOLE_FAKE_ROOT=' <<<"$cenv" && fail "the console runs in demo mode (CONSOLE_FAKE_ROOT is set)"
  mounts=$(docker inspect -f '{{range .Mounts}}{{println .Source}}{{end}}' "$c")
  if grep -qE '/secrets(/|$)|/\.env$|signal-cli-data|docker\.sock' <<<"$mounts"; then fail "the console can see secrets:"; sed 's/^/       /' <<<"$mounts"
  else pass "the console can't see .env, secrets/ or Signal's data"; fi
else
  warn "the console isn't running (docker compose up -d)"
fi
if [ "$auth" = off ]; then fail "CONSOLE_AUTH=off: the passkey lock is off"; else pass "the passkey lock is on"; fi
if [ -n "$rp" ]; then pass "CONSOLE_RP_ID is set ($rp)"; else fail "CONSOLE_RP_ID is empty: set it to your Tailscale Serve name"; fi
n=$(jq 'length' data/console/passkeys.json 2>/dev/null || echo 0)
if [ "${n:-0}" -ge 1 ]; then pass "$n passkey(s) enrolled"
else warn "no passkey yet: docker compose exec console python -m console.auth enroll"; fi

head_ "Containers"
if grep -E '^\s*image:' docker-compose.yml | grep -qv '@sha256:' || grep -E '^FROM' docker/*.Dockerfile | grep -qv '@sha256:'; then
  fail "an image isn't pinned by digest (docker-compose.yml image: / Dockerfile FROM need @sha256:)"
else
  pass "every image is pinned by digest"
fi
# Any container on this server, ours or not: either of these is root on the host.
risky=$(docker ps -q | xargs -r docker inspect | jq -r '.[] | select(.HostConfig.Privileged
  or ([.Mounts[].Source] | any(test("docker\\.sock")))) | .Name | ltrimstr("/")')
if [ -z "$risky" ]; then pass "no container on this server is privileged or has the Docker socket"
else fail "privileged or holding the Docker socket (each is root on this server): $(echo $risky)"; fi
for svc in signal-cli signal telegram console; do
  id=$(cid "$svc")
  [ -n "$id" ] || { warn "$svc isn't running"; continue; }
  j=$(docker inspect "$id" | jq '.[0]')
  bad=()
  [ "$(jq -r .HostConfig.Privileged <<<"$j")" = false ] || bad+=("privileged")
  jq -e '[.Mounts[].Source] | any(test("docker\\.sock"))' <<<"$j" >/dev/null && bad+=("has the Docker socket")
  jq -e '.HostConfig.CapDrop // [] | any(. == "ALL" or . == "CAP_ALL")' <<<"$j" >/dev/null || bad+=("keeps default capabilities")
  jq -e '[.HostConfig.PortBindings // {} | .[][]? | .HostIp] | any(. != "127.0.0.1")' <<<"$j" >/dev/null && bad+=("port published beyond 127.0.0.1")
  added=$(jq -r '.HostConfig.CapAdd // [] | map(sub("^CAP_"; "")) | sort | join(",")' <<<"$j")
  if [ "$svc" = signal-cli ]; then
    # third-party image: needs these five for its setup, then runs as its own user
    [ "$added" = "CHOWN,DAC_OVERRIDE,FOWNER,SETGID,SETUID" ] || bad+=("capabilities: ${added:-none}")
  else
    user=$(jq -r .Config.User <<<"$j")
    [ -n "$user" ] && [ "${user%%:*}" != 0 ] && [ "${user%%:*}" != root ] || bad+=("runs as root")
    [ "$(jq -r .HostConfig.ReadonlyRootfs <<<"$j")" = true ] || bad+=("writable filesystem")
    jq -e '.HostConfig.SecurityOpt // [] | any(startswith("no-new-privileges"))' <<<"$j" >/dev/null || bad+=("no no-new-privileges")
    [ -z "$added" ] || bad+=("extra capabilities: $added")
  fi
  if [ ${#bad[@]} = 0 ]; then pass "$svc is locked down"; else fail "$svc: $(IFS=,; echo "${bad[*]}" | sed 's/,/, /g')"; fi
done

head_ "Accounts and automations"
# ponytail: a session file appears on first connect, logged in or not, so only
# its absence says anything; a session that isn't logged in shows up below as
# an automation that keeps restarting.
[ -s secrets/telegram/telegram.session ] ||
  warn "Telegram isn't logged in: docker compose run --rm telegram python first_login.py"
s=$(cid signal)
if [ -n "$s" ]; then
  linked=$(docker exec "$s" python -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8080/v1/accounts", timeout=5).read().decode())' 2>/dev/null | jq 'length' 2>/dev/null)
  if [ "${linked:-0}" -ge 1 ]; then pass "Signal is linked"
  else warn "Signal isn't linked: docker compose run --rm signal python link.py"; fi
fi
for app in signal telegram; do
  sup=$app/control/supervisor
  [ -n "$(cid "$app")" ] || continue
  if [ "$(cat "$sup/state" 2>/dev/null)" = running ] && [ -n "$(find "$sup/alive" -mmin -1 2>/dev/null)" ]; then pass "the $app automation is running"
  elif [ -f "$sup/paused" ]; then warn "the $app automation is stopped (Start it on the console's Service tab)"
  else warn "the $app automation keeps restarting; is the account linked? (docker compose logs is off: run it once with docker compose run --rm $app python main.py --config config.json)"; fi
done

head_ "From outside (optional)"
pub=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p')
echo "From a machine that is NOT on your tailnet, run:  nmap -Pn -p- ${pub:-<public IP>}"
echo "Every port should show as filtered."

echo
if [ "$fails" = 0 ]; then printf '\033[32mLocked down.\033[0m %s warning(s).\n' "$warns"; else printf '\033[31m%s check(s) failed.\033[0m Fix those first.\n' "$fails"; exit 1; fi
