"""
first_login.py — One-time interactive Telegram login.

Run this ONCE on the machine before installing the launchd service:

    export $(grep -v '^#' .env | xargs)
    .venv/bin/python3 first_login.py

It will:
  1. connect to Telegram with your api_id / api_hash,
  2. prompt for the login code Telegram sends to your app/SMS,
  3. prompt for your 2FA cloud password if you have one,
  4. create the session file (default: logs/telegram.session).

After this succeeds, the daemon authenticates silently from that session
file forever — no further interactive input. If the session file is deleted
or the authorization is revoked, you must run this again (and every secret
chat will need to be re-established).

Loads .env automatically (via python-dotenv) for convenience — unlike main.py.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient

load_dotenv()


def main() -> None:
    api_id = os.getenv("TELEGRAM_API_ID", "")
    api_hash = os.getenv("TELEGRAM_API_HASH", "")
    phone = os.getenv("TELEGRAM_PHONE", "")
    session = os.getenv("TELEGRAM_SESSION", "logs/telegram.session")

    if not api_id or not api_hash:
        print("ERROR: set TELEGRAM_API_ID and TELEGRAM_API_HASH in .env first "
              "(get them from https://my.telegram.org).", file=sys.stderr)
        sys.exit(1)

    Path(session).parent.mkdir(parents=True, exist_ok=True)

    print(f"Logging in. Session file → {session}")
    if phone:
        print(f"Using phone {phone} (Telegram will send a login code).")
    else:
        print("No TELEGRAM_PHONE set — you'll be prompted for the number.")

    client = TelegramClient(session, int(api_id), api_hash)
    try:
        # .start() connects and handles the code + 2FA prompts interactively.
        client.start(phone=phone or None)
        me = client.loop.run_until_complete(client.get_me())
        uname = f"@{me.username}" if getattr(me, "username", None) else (me.first_name or "?")
        print(f"\n✅  Logged in as {uname} (id={me.id}).")
        print(f"   Session saved to {session}.")
        print("   You can now run list_chats.py and then install the service.")
    finally:
        client.disconnect()


if __name__ == "__main__":
    main()
