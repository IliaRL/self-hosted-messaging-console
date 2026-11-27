#!/usr/bin/env bash
# Sets up a fresh Ubuntu LTS server for the messaging console. Run it once, as
# root, from the cloned repo (anywhere but /root, e.g. /opt):
#
#   git clone <this repo> /opt/messaging-console
#   cd /opt/messaging-console && ./bootstrap.sh [user]     # user defaults to "console"
#
# What it does: security updates on automatically; a non-root user; SSH keys
# only, no root login; Docker and Tailscale; a firewall that lets nothing in
# except over Tailscale (it asks before closing SSH); the console published on
# your tailnet with Tailscale Serve. Safe to run again.
set -euo pipefail

APP_USER=${1:-console}
REPO=$(cd "$(dirname "$0")" && pwd)
PORT=8765
export DEBIAN_FRONTEND=noninteractive

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die() { printf '\n\033[31m%s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "Run this as root: sudo ./bootstrap.sh"
. /etc/os-release
[ "$ID" = ubuntu ] || die "This script is for Ubuntu LTS (found: $ID)."
case "$REPO" in /root|/root/*) die "Clone the repo outside /root (e.g. /opt/messaging-console): $APP_USER must be able to reach it." ;; esac
[ -s /root/.ssh/authorized_keys ] || [ -s "/home/$APP_USER/.ssh/authorized_keys" ] ||
  die "No SSH key in /root/.ssh/authorized_keys. Add your public key there first: password login is about to be turned off."

say "1/6 Updates, and security patches from now on automatically"
apt-get update -q
apt-get -y -q -o Dpkg::Options::=--force-confold upgrade
apt-get -y -q install ca-certificates curl jq ufw unattended-upgrades openssh-server
cat >/etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF

say "2/6 User $APP_USER; SSH with keys only, no root login"
id "$APP_USER" >/dev/null 2>&1 || adduser --disabled-password --gecos "" "$APP_USER"
install -d -m 700 -o "$APP_USER" -g "$APP_USER" "/home/$APP_USER/.ssh"
[ -s "/home/$APP_USER/.ssh/authorized_keys" ] ||
  install -m 600 -o "$APP_USER" -g "$APP_USER" /root/.ssh/authorized_keys "/home/$APP_USER/.ssh/authorized_keys"
usermod -aG sudo "$APP_USER"
if ! passwd -S "$APP_USER" | grep -q " P "; then
  echo "Choose a password for $APP_USER. Only sudo asks for it; SSH never does."
  passwd "$APP_USER"
fi
# sshd keeps the first value it reads, so this file goes first (cloud images
# often turn password login on in 50-cloud-init.conf).
cat >/etc/ssh/sshd_config.d/00-messaging-console.conf <<'EOF'
# Written by bootstrap.sh.
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
PubkeyAuthentication yes
EOF
mkdir -p /run/sshd && sshd -t
systemctl try-reload-or-restart ssh

say "3/6 Docker and Tailscale"
install -d -m 755 /etc/apt/keyrings
if ! dpkg -s docker-ce >/dev/null 2>&1; then
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $VERSION_CODENAME stable" \
    >/etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get -y -q install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
# ponytail: the docker group is root-equivalent; it's the owner's own account,
# and running everything through sudo adds typing, not safety.
usermod -aG docker "$APP_USER"
if ! dpkg -s tailscale >/dev/null 2>&1; then
  curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/$VERSION_CODENAME.noarmor.gpg" -o /usr/share/keyrings/tailscale-archive-keyring.gpg
  curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/$VERSION_CODENAME.tailscale-keyring.list" -o /etc/apt/sources.list.d/tailscale.list
  apt-get update -q
  apt-get -y -q install tailscale
fi
if [ "$(tailscale status --json | jq -r .BackendState)" != Running ]; then
  echo "Sign this server in to your tailnet: open the link below."
  tailscale up
fi
TS_IP=$(tailscale ip -4 | head -n1)
RP_ID=$(tailscale status --json | jq -r '.Self.DNSName | rtrimstr(".")')
[ -n "$TS_IP" ] && [ -n "$RP_ID" ] || die "Tailscale is up but has no address or name yet. Run this again in a minute."

say "4/6 Firewall: nothing gets in except over Tailscale"
cat <<EOF
Next, every inbound port closes, SSH included. From then on this server is
reachable only from your tailnet:

    ssh $APP_USER@$TS_IP

If that ever stops working, your VPS provider's web console is the way back in.
Test it now, from another terminal on a device in your tailnet, before going on.
EOF
read -r -p "Did that log you in? Type yes to close the firewall: " answer
[ "$answer" = yes ] || die "Stopped before closing the firewall. Get SSH over Tailscale working, then run this again."
# reset first: provider images often ship an "allow 22" rule.
ufw --force reset >/dev/null
ufw default deny incoming
ufw default allow outgoing
ufw allow in on tailscale0
ufw --force enable

say "5/6 The console on your tailnet: https://$RP_ID"
# If HTTPS isn't on for your tailnet yet, this prints a link to turn it on.
tailscale serve --bg --https=443 "http://127.0.0.1:$PORT"
cd "$REPO"
[ -f .env ] || install -m 600 .env.example .env
set_env() { if grep -q "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env; else echo "$1=$2" >>.env; fi; }
set_env CONSOLE_RP_ID "$RP_ID"
set_env APP_UID "$(id -u "$APP_USER")"
set_env APP_GID "$(id -g "$APP_USER")"
for app in signal telegram; do [ -f "$app/config.json" ] || cp "$app/config.example.json" "$app/config.json"; done
install -d -m 700 secrets secrets/telegram data data/console
chown -R "$APP_USER:$APP_USER" "$REPO"
chmod 600 .env

say "6/6 Done. The rest happens as $APP_USER, on this server's shell"
cat <<EOF
These steps hand over account access, so none of them is possible from the web page.

    ssh $APP_USER@$TS_IP
    cd $REPO
    nano .env                       # your Telegram app and phone, Signal number, TZ
    docker compose build
    docker compose run --rm telegram python first_login.py
    docker compose up -d signal-cli
    docker compose run --rm signal python link.py
    docker compose up -d
    docker compose exec console python -m console.auth enroll

Then open https://$RP_ID on your phone, tap "Add a passkey" and enter the code,
and check it is all locked down:  sudo ./doctor.sh
EOF
