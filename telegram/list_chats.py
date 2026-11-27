"""
list_chats.py — List your Telegram chats (groups, channels, and people you've
DM'd) with the exact IDs to paste into config.json.

    export $(grep -v '^#' .env | xargs)
    .venv/bin/python3 list_chats.py

This is the Telegram analogue of signal-automation's list_groups.py.

For each dialog it prints the canonical integer ID (via utils.get_peer_id, so
supergroups get their -100… form correct), the recommended recipient "type",
and the title/name — formatted as a ready-to-edit config snippet.

NOTE: Secret chats are NOT regular dialogs and won't appear here. Use
setup_secret.py to create one and obtain its id.
"""

from __future__ import annotations

import argparse
import os
import sys

from dotenv import load_dotenv
from telethon import TelegramClient, utils
from telethon.tl.types import User, Chat, Channel

load_dotenv()


async def run(client: TelegramClient, archived: bool, dms_only: bool) -> None:
    scope = "archived " if archived else ""
    print(f"\n# ─── Your {scope}Telegram chats (copy the ones you want into config.json) ───\n")
    groups, dms = [], []

    # archived=True restricts to the archived folder; None (default) = all folders.
    async for dialog in client.iter_dialogs(archived=True if archived else None):
        entity = dialog.entity
        peer_id = utils.get_peer_id(entity)

        if isinstance(entity, User):
            if entity.bot:
                continue
            name = utils.get_display_name(entity) or (f"@{entity.username}" if entity.username else str(peer_id))
            dms.append((peer_id, name, entity.username))
        elif isinstance(entity, (Chat, Channel)):
            # Treat both basic groups and supergroups/channels as "group".
            name = getattr(entity, "title", None) or str(peer_id)
            groups.append((peer_id, name))

    if not dms_only and groups:
        print("  # Groups / channels — type \"group\":")
        for pid, name in groups:
            print(f'    {{ "type": "group",  "id": {pid}, "name": {name!r}, "enabled": false }},')

    if dms:
        print("\n  # Direct messages — type \"dm\":")
        for pid, name, uname in dms:
            hint = f"  (@{uname})" if uname else ""
            print(f'    {{ "type": "dm",     "id": {pid}, "name": {name!r}, "enabled": false }},{hint}')

    print("\n# Set \"enabled\": true on the ones you want, and move them into the")
    print("# \"recipients\" array in config.json. For secret chats, run setup_secret.py.\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="List your Telegram chats with pasteable IDs.")
    parser.add_argument("--archived", action="store_true",
                        help="only list chats in your archived folder")
    parser.add_argument("--dms", action="store_true",
                        help="only list people you can direct-message (hide groups)")
    args = parser.parse_args()

    api_id = os.getenv("TELEGRAM_API_ID", "")
    api_hash = os.getenv("TELEGRAM_API_HASH", "")
    session = os.getenv("TELEGRAM_SESSION", "logs/telegram.session")
    if not api_id or not api_hash:
        print("ERROR: set TELEGRAM_API_ID / TELEGRAM_API_HASH in .env.", file=sys.stderr)
        sys.exit(1)

    with TelegramClient(session, int(api_id), api_hash) as client:
        if not client.loop.run_until_complete(client.is_user_authorized()):
            print("ERROR: not authorized. Run first_login.py first.", file=sys.stderr)
            sys.exit(1)
        client.loop.run_until_complete(run(client, archived=args.archived, dms_only=args.dms))


if __name__ == "__main__":
    main()
