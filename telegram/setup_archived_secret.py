"""
setup_archived_secret.py — One-shot: set up automated recipients for EVERY
person in your archived folder.

Up to --secret-limit (default 10) people are invited to an end-to-end-encrypted
SECRET chat (auto-deletes 1 day after read). Everyone else is added as a regular
DM recipient. Both kinds land in config.json → recipients[] as enabled entries,
so the scheduler sends to all of them on schedule.

    docker compose run --rm telegram python setup_archived_secret.py            # defaults: 10 secret
    docker compose run --rm telegram python setup_archived_secret.py --secret-limit 5
    docker compose run --rm telegram python setup_archived_secret.py --dry-run  # list, send nothing

⚠️  PEER ACCEPTANCE (secret chats only)
   A secret chat is a handshake: until that person taps "Accept" in Telegram,
   scheduled sends to them are silently skipped (daemon logs SecretChatNotReady
   and moves on). Regular DMs need no acceptance and send immediately. Nothing
   here can force acceptance — it's Telegram's E2E consent step.

⚠️  SINGLE PROCESS
   Stop Telegram first (it holds the session file open):
       console > Service > Stop

Options
-------
  --secret-limit N   max people invited as secret chats (default 10). The rest
                     become regular DM recipients.
  --delay SECONDS    pause between secret-chat requests (default 8, rate-limit
                     safety).
  --limit N          cap on total people processed this run (default 100).
  --dry-run          list who would become secret vs DM, without sending or
                     writing anything.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient, utils
from telethon.tl.types import User
from telethon_secret_chat import SecretChatManager

load_dotenv()

CONFIG_FILE = Path(__file__).parent / "config.json"


def _indexed_recipients(recipients: list) -> tuple[set[int], set[int]]:
    """Return (secret_user_ids, dm_user_ids) already present in config."""
    secret_ids, dm_ids = set(), set()
    for r in recipients:
        uid = r.get("user_id")
        if uid is None:
            continue
        if r.get("type") == "secret":
            secret_ids.add(uid)
        elif r.get("type") == "dm":
            dm_ids.add(uid)
    return secret_ids, dm_ids


def _merge_recipients(new_entries: list[dict]) -> int:
    """Merge new recipients into config.json, deduped by user_id. Returns added count."""
    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    recipients = cfg.setdefault("recipients", [])
    secret_ids, dm_ids = _indexed_recipients(recipients)

    added = 0
    for entry in new_entries:
        uid = entry["user_id"]
        if entry["type"] == "secret":
            if uid in secret_ids or uid in dm_ids:
                continue
            secret_ids.add(uid)
        else:  # dm
            if uid in secret_ids or uid in dm_ids:
                continue
            dm_ids.add(uid)
        recipients.append(entry)
        added += 1

    CONFIG_FILE.write_text(
        json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return added


async def run(secret_limit: int, delay: float, limit: int, dry_run: bool) -> None:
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

    manager = SecretChatManager(client, session=conn, auto_accept=False)

    # ── Collect archived people (users, not bots) ───────────────────────────
    people: list[tuple[int, str]] = []  # (user_id, display_name)
    async for dialog in client.iter_dialogs(archived=True):
        entity = dialog.entity
        if not isinstance(entity, User) or entity.bot:
            continue
        uid = entity.id
        name = utils.get_display_name(entity) or (
            f"@{entity.username}" if entity.username else str(uid)
        )
        people.append((uid, name))

    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    existing_secret, existing_dm = _indexed_recipients(cfg.get("recipients", []))

    # People not yet configured anywhere.
    pending = [(uid, nm) for uid, nm in people
               if uid not in existing_secret and uid not in existing_dm]
    pending = pending[:limit]

    # First secret_limit of the pending list become SECRET; the rest become DM.
    secret_targets = pending[:secret_limit]
    dm_targets = pending[secret_limit:]

    print(f"\nArchived people found:     {len(people)}")
    print(f"Already configured:        {len(people) - len(pending)}")
    print(f"→ new SECRET chats:        {len(secret_targets)}  (peer must Accept)")
    print(f"→ new regular DMs:         {len(dm_targets)}\n")

    if dry_run:
        for uid, nm in secret_targets:
            print(f"  [secret] {nm!r} (user_id={uid})")
        for uid, nm in dm_targets:
            print(f"  [dm]     {nm!r} (user_id={uid})")
        print("\n--dry-run: nothing sent, nothing written. Re-run without --dry-run.")
        await client.disconnect()
        conn.close()
        return

    if not pending:
        print("Nothing to do — everyone is already in config.json.")
        await client.disconnect()
        conn.close()
        return

    new_entries: list[dict] = []

    # ── Invite the secret targets, paced ────────────────────────────────────
    for i, (uid, nm) in enumerate(secret_targets, 1):
        try:
            entity = await client.get_entity(uid)
            chat_id = await manager.start_secret_chat(entity)
            new_entries.append({
                "type": "secret", "id": chat_id, "name": nm,
                "user_id": uid, "enabled": True,
            })
            print(f"  [{i}/{len(secret_targets)}] secret invite → {nm!r} (id={chat_id})")
        except Exception as exc:  # noqa: BLE001
            # Fall back to a regular DM for this person instead of dropping them.
            print(f"  [{i}/{len(secret_targets)}] secret FAILED {nm!r}: {exc} — adding as DM instead")
            new_entries.append({
                "type": "dm", "id": uid, "name": nm,
                "user_id": uid, "enabled": True,
            })
        if i < len(secret_targets):
            await asyncio.sleep(delay)

    # ── Add the rest as regular DM recipients (no network round-trip needed) ─
    for uid, nm in dm_targets:
        new_entries.append({
            "type": "dm", "id": uid, "name": nm,
            "user_id": uid, "enabled": True,
        })

    conn.commit()
    await client.disconnect()
    conn.close()

    added = _merge_recipients(new_entries)
    print(f"\n✅  Wrote {added} new recipient(s) to config.json "
          f"({sum(1 for e in new_entries if e['type']=='secret')} secret, "
          f"{sum(1 for e in new_entries if e['type']=='dm')} DM).")
    print("\n>>> ASK EACH SECRET-CHAT PERSON TO OPEN TELEGRAM AND TAP ACCEPT. <<<")
    print("    Regular-DM recipients need no acceptance.")
    print("\nNext: start Telegram again (console > Service > Start).")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--secret-limit", type=int, default=10,
                   help="max people invited as secret chats (default 10)")
    p.add_argument("--delay", type=float, default=8.0,
                   help="seconds between secret-chat requests (default 8)")
    p.add_argument("--limit", type=int, default=100,
                   help="cap on total people processed this run (default 100)")
    p.add_argument("--dry-run", action="store_true",
                   help="list who would become secret vs DM without sending/writing")
    args = p.parse_args()
    asyncio.run(run(args.secret_limit, args.delay, args.limit, args.dry_run))


if __name__ == "__main__":
    main()
