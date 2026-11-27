"""
setup_secret.py — Create an end-to-end-encrypted secret chat with one user
and print the secret-chat ID to paste into config.json.

    export $(grep -v '^#' .env | xargs)
    .venv/bin/python3 setup_secret.py @username
    .venv/bin/python3 setup_secret.py 123456789        # or a user ID

What happens
------------
1. We send the secret-chat request to the target user.
2. THE OTHER PERSON MUST OPEN TELEGRAM AND ACCEPT THE SECRET CHAT.
   (Secret chats are a handshake; nothing can be sent until they accept.)
3. Once accepted, the established chat is saved into the shared secret-chat
   SQLite DB (the same one the daemon uses), and we print its integer id.
4. Add a recipient to config.json:
        { "type": "secret", "id": <printed id>, "name": "Their Name", "enabled": true }

This script writes to the SAME secret DB as the daemon. Do NOT run it while
the main service is running against the same session, or two processes will
contend for the Telethon session file. Stop Telegram first
(console > Service > Stop), run this with
`docker compose run --rm telegram python setup_secret.py ...`, then start it again.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon_secret_chat import SecretChatManager

load_dotenv()

ACCEPT_TIMEOUT = 180  # seconds to wait for the peer to accept


async def run(peer: str) -> None:
    api_id = os.getenv("TELEGRAM_API_ID", "")
    api_hash = os.getenv("TELEGRAM_API_HASH", "")
    session = os.getenv("TELEGRAM_SESSION", "logs/telegram.session")
    secret_db = os.getenv("TELEGRAM_SECRET_DB", "logs/secret_chats.db")
    if not api_id or not api_hash:
        print("ERROR: set TELEGRAM_API_ID / TELEGRAM_API_HASH in .env.", file=sys.stderr)
        sys.exit(1)

    Path(secret_db).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(secret_db, check_same_thread=False)

    client = TelegramClient(session, int(api_id), api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        print("ERROR: not authorized. Run first_login.py first.", file=sys.stderr)
        sys.exit(1)

    established: dict = {}

    async def on_created(chat, created_by_me):  # noqa: ANN001
        established["chat"] = chat

    manager = SecretChatManager(client, session=conn, auto_accept=False,
                                new_chat_created=on_created)

    # Resolve the target so we give a friendly name and validate it exists.
    entity = await client.get_entity(peer)
    name = getattr(entity, "first_name", None) or getattr(entity, "username", None) or str(peer)

    print(f"Requesting a secret chat with {name} …")
    chat_id = await manager.start_secret_chat(entity)
    print(f"Secret-chat request sent (temp id={chat_id}).")
    print(f"\n>>> Ask {name} to OPEN TELEGRAM AND ACCEPT THE SECRET CHAT now. <<<")
    print(f"    Waiting up to {ACCEPT_TIMEOUT}s for acceptance…\n")

    waited = 0
    while waited < ACCEPT_TIMEOUT:
        # Once finished, the chat is retrievable from the manager/session.
        try:
            chat = manager.get_secret_chat(chat_id)
            if chat is not None and getattr(chat, "auth_key", None):
                print(f"✅  Secret chat established with {name}.")
                print("\n    Add this to config.json -> recipients:")
                print(f'    {{ "type": "secret", "id": {chat_id}, "name": {name!r}, "enabled": true }}\n')
                await client.disconnect()
                conn.commit(); conn.close()
                return
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(3)
        waited += 3

    print("\n⏱  Timed out waiting for acceptance. The request is still pending —")
    print("   once the person accepts, re-run this script (it will detect the")
    print("   established chat) or just check that the id above appears in the")
    print(f"   secret DB ({secret_db}).")
    await client.disconnect()
    conn.commit(); conn.close()


def main() -> None:
    if len(sys.argv) != 2:
        print("Usage: python setup_secret.py <@username | user_id>", file=sys.stderr)
        sys.exit(2)
    asyncio.run(run(sys.argv[1]))


if __name__ == "__main__":
    main()
