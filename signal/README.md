# Signal Automation

Containerised Signal group message scheduler built on
[signal-cli-rest-api](https://github.com/bbernhard/signal-cli-rest-api).
Runs locally with **OrbStack** (macOS) and drops onto any Ubuntu VPS unchanged.

---

## Project Structure

```
signal-automation/
├── docker-compose.yml   # Container definition
├── config.json          # Schedule, groups, API settings
├── .env.example         # Copy → .env and fill in secrets
├── main.py              # Entry point — starts the scheduler
├── list_groups.py       # ← Discovery helper: list group names + IDs
├── signal_client.py     # HTTP client for signal-cli REST API
├── scheduler.py         # Maps config entries to schedule library jobs
├── config_loader.py     # JSON loader with ${ENV_VAR} substitution
├── requirements.txt
└── logs/                # Created automatically at runtime
```

---

## 1 — Prerequisites (macOS / OrbStack)

| Tool | Install |
|------|---------|
| OrbStack | <https://orbstack.dev> |
| Python 3.11+ | `brew install python` |
| (optional) virtualenv | `python -m venv .venv` |

> **OrbStack users:** `host.docker.internal` resolves to your Mac automatically — no extra flags needed.

---

## 2 — First-time Setup

### 2.1 Clone / copy this directory

```bash
cd ~/Projects
git clone <your-repo-url> signal-automation
cd signal-automation
```

### 2.2 Create your `.env` file

```bash
cp .env.example .env
```

Edit `.env` and fill in your values:

```dotenv
SIGNAL_PHONE_NUMBER=+15550001234    # Your Signal-registered number (E.164)
SIGNAL_GROUP_ID_1=YOUR_BASE64_GROUP_ID
```

> Group IDs are base64 strings that look like `group.c2lnbmFsLWdyb3Vw...`.
> You'll retrieve them in Step 4.

### 2.3 Install Python dependencies

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

---

## 3 — Start the Signal API Container

```bash
docker compose up -d
```

Verify it is healthy:

```bash
docker compose ps
# signal-api   running (healthy)   127.0.0.1:8080->8080/tcp

curl http://127.0.0.1:8080/v1/health
# {"status":"ok"}
```

---

## 4 — Link Your Signal Account

Signal uses device-linking — your phone stays the primary device.
The container handles this via a QR code or a link URI.

### Option A — QR Code (easiest)

```bash
# 1. Request a linking URI
curl -s -X POST "http://127.0.0.1:8080/v1/qrcodelink?device_name=signal-bot" \
     -H "Content-Type: application/json" | cat

# The API returns a URI like: sgnl://linkdevice?uuid=...&pub_key=...
```

Paste that URI into a QR-code generator (e.g. `qrencode` or any online tool):

```bash
brew install qrencode
qrencode -t ansiutf8 'sgnl://linkdevice?uuid=...&pub_key=...'
```

On your phone: **Signal → Settings → Linked Devices → Link New Device** → scan.

### Option B — Using the container's exec shell

```bash
docker exec -it signal-api signal-cli \
  -a +15550001234 link \
  --name "signal-bot"
# Prints: tsdevice:/?uuid=...  ← convert this to a QR code as above
```

### 4.1 — Verify the account is registered

```bash
curl http://127.0.0.1:8080/v1/accounts
# ["+15550001234"]
```

### 4.2 — Retrieve your Group IDs

Use the built-in discovery helper — see **§ 4.5 Discovery** below for the
full walkthrough. The short version:

```bash
python list_groups.py
```

Copy the Group ID from the printed table into your `.env`:

```dotenv
SIGNAL_GROUP_ID_1=group.XXXXXXXXXXXXXXXX==
```

### 4.5 — Discovery: list all groups with `list_groups.py`

Once the container is running and your account is linked, run the discovery
script to get a clean table of every group Signal knows about:

```bash
# .env is loaded automatically — no manual export needed
python list_groups.py
```

Example output:

```
🔍  Querying groups for +15550001234  →  http://127.0.0.1:8080

  Found 3 group(s):

+-----------------------------+------------------------------------------+
| Group Name                  | Group ID                                 |
+=============================+==========================================+
| Team Announcements          | group.c2lnbmFsLWdyb3VwLWlk==            |
| Project Alpha               | group.YW5vdGhlcmdyb3VwaWQ=              |
| Family Chat                 | group.ZmFtaWx5Z3JvdXBpZA==              |
+-----------------------------+------------------------------------------+

💡  Missing a group?
    Signal only syncs groups that have had recent activity on this
    linked device. If a group is absent from the list above:
      1. Open Signal on your phone.
      2. Send any message in that group (even a space + delete).
      3. Wait 10–15 seconds, then re-run this script.

    Once you have the correct Group ID, copy it into your .env:
      SIGNAL_GROUP_ID_1=<Group ID from the table above>
    Then reference it in config.json as: "${SIGNAL_GROUP_ID_1}"
```

**Override the API URL** (e.g. after a port change):

```bash
python list_groups.py --api-url http://127.0.0.1:9090
```

---

## 5 — Configure Your Schedule

Edit `config.json`:

```json
{
  "schedule": [
    {
      "time": "09:00",
      "days": ["monday", "wednesday", "friday"],
      "message": "Good morning! 🌅",
      "image_path": null,
      "enabled": true
    }
  ]
}
```

Valid day names: `monday tuesday wednesday thursday friday saturday sunday`

To attach an image, set `"image_path"` to a relative path:

```json
"image_path": "assets/banner.png"
```

---

## 6 — Run the Scheduler

```bash
# Load secrets from .env, then start
export $(grep -v '^#' .env | xargs)
python main.py
```

### One-shot test (sends immediately, then exits)

```bash
python main.py --send-test
```

### Custom config path

```bash
python main.py --config /etc/signal-automation/config.json
```

Logs are written to `logs/signal_automation.log` (rotating, 5 MiB max).

---

## 7 — Deploy to a Ubuntu VPS

### 7.1 — Server prerequisites

```bash
# Run as root or sudo user
apt update && apt upgrade -y
apt install -y docker.io docker-compose-plugin python3 python3-pip python3-venv curl git

# Add your deploy user to the docker group
usermod -aG docker $USER
newgrp docker
```

### 7.2 — Copy the project

```bash
# From your Mac:
rsync -avz --exclude '.venv' --exclude 'logs/' \
  ~/Projects/signal-automation/ \
  user@your-vps-ip:/opt/signal-automation/
```

Or via git:

```bash
# On the VPS:
git clone <your-repo-url> /opt/signal-automation
cd /opt/signal-automation
cp .env.example .env && nano .env   # fill in secrets
```

### 7.3 — VPS-specific Docker Compose tweak

On a Linux VPS, `host.docker.internal` requires an explicit mapping.
Uncomment these lines in `docker-compose.yml`:

```yaml
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

### 7.4 — Start the container

```bash
cd /opt/signal-automation
docker compose up -d
```

Re-link your Signal account using the same QR-code flow from Step 4
(the volume persists auth data across reboots).

### 7.5 — Install Python environment

```bash
cd /opt/signal-automation
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 7.6 — Run as a systemd service

```bash
# Create the service unit
cat > /etc/systemd/system/signal-automation.service << 'EOF'
[Unit]
Description=Signal Automation Scheduler
After=docker.service network-online.target
Requires=docker.service

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/opt/signal-automation
EnvironmentFile=/opt/signal-automation/.env
ExecStart=/opt/signal-automation/.venv/bin/python main.py
Restart=on-failure
RestartSec=15s
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now signal-automation
systemctl status signal-automation
```

View live logs:

```bash
journalctl -u signal-automation -f
# or
tail -f /opt/signal-automation/logs/signal_automation.log
```

---

## 8 — Security Checklist

| Item | Recommendation |
|------|---------------|
| API port | Bound to `127.0.0.1:8080` only — never expose publicly |
| `.env` file | `chmod 600 .env` on the VPS |
| Firewall | `ufw allow ssh && ufw enable` — block 8080 externally |
| SSH | Disable password auth; use key-based login |
| Updates | `docker compose pull && docker compose up -d` to update the image |

---

## 9 — Troubleshooting

| Symptom | Fix |
|---------|-----|
| `Signal API is not reachable` | Run `docker compose up -d` and wait ~20 s for healthcheck |
| `Environment variable not set` | Ensure you `export $(grep -v '^#' .env \| xargs)` before running |
| QR code not scanning | Make sure you scanned within 60 s; regenerate if expired |
| `404` on `/v1/groups` | The account isn't linked — redo Step 4 |
| Messages not sending | Check `logs/signal_automation.log`; also check `docker compose logs signal-api` |
| OrbStack port conflict | Another process may hold 8080; change the host port in `docker-compose.yml` |

---

## 10 — Updating

```bash
# Pull latest image
docker compose pull
docker compose up -d

# Update Python deps
source .venv/bin/activate
pip install -r requirements.txt --upgrade
```

---

*Generated for OrbStack (macOS) + Ubuntu VPS deployment.*

## Per-contact settings (runner v2)

All optional — a config without them behaves exactly as before. Usually set
from the messaging console; see `policy.py` for the rules.

| Key | Where | Effect |
|---|---|---|
| `targets: {"tags": [...], "ids": [...]}` | schedule slot | Send only to recipients with one of those tags or ids (still must be enabled). |
| `variant: "<name>"` | schedule slot | Use the `## Message: <name>` / `## Image: <name>` section of MESSAGE.md. |
| `date: "YYYY-MM-DD"` | schedule slot | One-off send on that date instead of `days`. |
| `tags: [...]` | recipient | Labels for `targets`. |
| `paused_until: "YYYY-MM-DD"` | recipient | Skipped by scheduled sends through that date. |
| `bypass_threshold: true` | recipient | Never skipped for low activity. |
| `pacing: {"min_seconds": 20, "max_seconds": 60}` | top level | Random wait between recipients of one send. |
| `blackout_dates: [...]` | top level | No scheduled sends on those dates. |

Each send time now runs as one job that goes through its recipients in order
(paced), instead of one job per recipient firing at the same moment.

The running automation also:

- writes `logs/runner.json` (what it supports) on startup
- writes `logs/chats.json` (chats/groups it can reach) on startup
- appends one line per recipient outcome to `logs/sends.jsonl`, with no message text
- every 15 s, runs requests the console drops in `control/` (send now, test, and on
  Telegram, reply), deleting each file before acting on it

Tests: `PYTHONPATH=. uv run --no-project --with pytest --with-requirements requirements.txt python -m pytest tests`
