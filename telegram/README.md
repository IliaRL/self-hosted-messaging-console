# Telegram Automation

Self-hosted scheduler that posts messages (text + optional image) to Telegram
**group chats, direct messages, and end-to-end-encrypted secret chats** on a
custom schedule — and forwards incoming DMs/secret messages to your phone via
[ntfy.sh](https://ntfy.sh). Runs as a single macOS `launchd` service.

It logs in as **your personal Telegram account** (a "userbot"), so messages
show as coming from you. This is required: Telegram's *bot* API cannot use
secret chats — only a real account can.

> Sibling of the `signal-automation` project; same design (edit `MESSAGE.md`,
> custom `/schedule`, pick exactly who you send to), adapted for Telegram.

---

## 1. Prerequisites

- macOS, Python 3.9+ (the bundled `.venv` is already created).
- A Telegram account and the phone it's registered to.
- **API credentials** from <https://my.telegram.org>:
  1. Log in with your phone number.
  2. Go to **API development tools**, create an app (any name/platform).
  3. Copy the **`api_id`** and **`api_hash`**.

## 2. Configure secrets

```bash
cd ~/telegram-automation
cp .env.example .env
# Edit .env and fill in:
#   TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_PHONE, NTFY_TOPIC
```

Install dependencies (already installed in the venv, but to reproduce):

```bash
.venv/bin/pip install -r requirements.txt
```

## 3. Log in once (interactive)

```bash
export $(grep -v '^#' .env | xargs)
.venv/bin/python3 first_login.py
```

Telegram sends a login code to your app/SMS — type it in, plus your 2FA
password if you have one. This creates `logs/telegram.session`. **After this,
the service runs headlessly forever** from that session file.

> ⚠️ Keep `logs/telegram.session` and `logs/secret_chats.db` safe and private —
> they are credentials. If you lose them you must log in again **and**
> re-establish every secret chat.

## 4. Choose your recipients

### Groups and DMs — discover IDs:

```bash
.venv/bin/python3 list_chats.py
```

This prints ready-to-paste config snippets for every group and person you've
chatted with. Copy the ones you want into the `recipients` array in
`config.json` and set `"enabled": true`.

### Secret chats (end-to-end encrypted) — create each one:

```bash
# Stop the service first if it's running (single-process rule):
bash install-service.sh stop

.venv/bin/python3 setup_secret.py @their_username
```

The other person must **open Telegram and tap Accept** on the secret chat.
Once accepted, the script prints a line like:

```json
{ "type": "secret", "id": 1234567890, "name": "Their Name", "enabled": true }
```

Add it to `recipients` in `config.json`.

> Secret chats are strictly 1:1 — there are no secret group chats.

## 5. Set your message and schedule

**Message + image** — edit `MESSAGE.md`:

```markdown
## Message
Your text here

## Image
/absolute/path/to/image.jpg     (leave blank for text-only)
```

Then apply it to every schedule slot:

```bash
.venv/bin/python3 update_message.py
```

**Schedule** — edit the `schedule` array in `config.json`. Each slot has a
`time` (`"HH:MM"`, 24h) and a `days` list. Add, remove, or edit slots freely:

```json
{
  "time": "08:30",
  "days": ["monday", "wednesday", "friday"],
  "message": "...",
  "image_path": null,
  "enabled": true
}
```

(`message`/`image_path` are overwritten by `update_message.py`, so edit those
via `MESSAGE.md`; edit `time`/`days`/`enabled` directly here.)

**Quiet-group gating** — `min_messages_threshold` (default 8) skips a scheduled
send to a **group** unless it has received that many messages since the last
automated send. DMs and secret chats are never gated. Set it to `0` to disable.

## 6. Test, then install

```bash
export $(grep -v '^#' .env | xargs)

# Send a one-shot test to every enabled recipient (bypasses the quiet-group gate):
.venv/bin/python3 main.py --send-test

# When happy, install the background service:
bash install-service.sh
```

Verify it's running:

```bash
tail -f logs/telegram_automation.log
```

## Commands reference

| Task | Command |
|---|---|
| One-time login | `python first_login.py` |
| List chats + IDs | `python list_chats.py` |
| Create a secret chat | `python setup_secret.py @username` |
| Run scheduler + listener | `python main.py` |
| Test send (all recipients) | `python main.py --send-test` |
| Send real message now | `python main.py --send-now` |
| Apply MESSAGE.md | `python update_message.py` |
| Install / restart service | `bash install-service.sh` |
| Stop / uninstall | `bash install-service.sh stop` \| `uninstall` |

## How it works (one diagram)

```
.env ─▶ start_automation.sh ─▶ main.py ─┬─ schedule loop ─▶ Telethon ─▶ groups / DMs
                                        │                 └▶ secret-chat mgr ─▶ secret chats
                                        └─ incoming events ─┬─ group msgs ─▶ activity DB (gate)
                                                            └─ DMs / secret ─▶ ntfy.sh push
```

## Notes & limitations

- **Single process.** Don't run `main.py` and `setup_secret.py` at the same time
  (they share the Telegram session file). Stop the service, run setup, restart.
- **Secret-chat status.** Groups and DMs use Telethon's stable API. Secret chats
  rely on the `telethon-secret-chat` extension; the code is in place and
  import-verified, but exercise a real `--send-test` to a secret recipient to
  confirm delivery in your environment.
- **Don't get banned.** This is your real account. Very high-frequency automated
  sending can trip Telegram's anti-spam. The default schedule is modest; keep it
  reasonable.
- **Missed pushes.** Telegram doesn't replay a direct message that arrives
  while this restarts, so every 5 minutes (and right after a start) it looks
  for direct messages Telegram has unread from inside `keep_hours` that the
  Chats store lacks, saves them and sends one alert. The console's "Check
  Telegram" (an `unread` request) does the same with no time limit. Opening a
  chat in the console doesn't mark it read on Telegram.
- **Unread is kept.** `message_store` keeps a direct message you haven't opened
  in the console past `keep_hours`, for up to 30 days (`seen` requests clear it).
```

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
