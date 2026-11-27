"""
activity_tracker.py — Track incoming group message counts to gate scheduled
sends, so quiet groups don't get spammed.

This is the Telegram port of signal-automation's ``group_activity.py``.

KEY SIMPLIFICATION vs. Signal
-----------------------------
The Signal version had to reconcile *two different base64 encodings* of the
same group ID (``GET /v1/groups`` double-base64 vs. WebSocket single-base64)
through a fragile ``_normalize()`` helper — if any DB access skipped it, the
activity count silently stuck at 0 and every send got gated off.

Telegram has no such problem: every chat/user is identified by a plain
**integer** ID, and Telethon's ``utils.get_peer_id()`` yields one canonical
form. So the canonical DB key here is simply ``str(chat_id)`` — no encoding
layers, no normalization footgun.

Scope
-----
Gating applies to **groups only**. DMs and secret chats are never gated
(the caller in main.py simply never invokes the threshold check for them),
matching the project requirement that personal messages always send.

Schema
------
group_messages  — one row per incoming group message (chat_id, received_at)
last_send       — one row per group, updated each time we send to it
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

logger = logging.getLogger(__name__)

DB_PATH = Path("logs/activity.db")


# ── Internal helpers ───────────────────────────────────────────────────────────

def _connect() -> sqlite3.Connection:
    """Open a WAL-mode connection to the activity database.

    WAL mode is retained from the Signal design: even though Telegram runs as
    a single process, WAL keeps reads/writes safe if a helper script (e.g.
    list_chats.py) ever opens the same DB concurrently, and it is strictly
    better for durability with negligible cost.
    """
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA secure_delete=ON")  # deleted rows are overwritten, not left in free pages
    return conn


def _key(chat_id: int | str) -> str:
    """Return the canonical DB key for a Telegram chat/group ID.

    Telegram IDs are integers; we store them as their plain string form.
    Accepts an int or a numeric string and always returns the string form so
    both the listener (event.chat_id, an int) and the scheduler (config value,
    which may load as int) resolve to the same row.
    """
    return str(int(chat_id))


# ── Public API ─────────────────────────────────────────────────────────────────

def init_db() -> None:
    """Create the tables and indexes if they do not already exist."""
    try:
        with _connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS group_messages (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id     TEXT NOT NULL,
                    received_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE INDEX IF NOT EXISTS idx_gm_chat_id
                    ON group_messages (chat_id, received_at);

                CREATE TABLE IF NOT EXISTS last_send (
                    chat_id TEXT PRIMARY KEY,
                    sent_at TEXT NOT NULL DEFAULT (datetime('now'))
                );

                -- Who has DM'd us and when, so the console can offer a reply
                -- picker. Deliberately NO message column (same as Signal's
                -- dm_senders): storing bodies would make this a transcript.
                CREATE TABLE IF NOT EXISTS dm_senders (
                    number    TEXT PRIMARY KEY,
                    name      TEXT NOT NULL DEFAULT '',
                    last_seen TEXT NOT NULL DEFAULT (datetime('now'))
                );
            """)
        logger.debug("activity DB initialised at %s", DB_PATH)
    except Exception as exc:  # noqa: BLE001
        logger.error("activity_tracker.init_db failed: %s", exc)


def record_group_message(chat_id: int | str) -> None:
    """
    Record one incoming message for *chat_id*.
    Called by the listener in main.py for every message arriving in a group.
    """
    try:
        key = _key(chat_id)
    except (TypeError, ValueError):
        logger.warning("record_group_message: bad chat_id %r — ignoring.", chat_id)
        return
    try:
        with _connect() as conn:
            conn.execute(
                "INSERT INTO group_messages (chat_id) VALUES (?)", (key,)
            )
        logger.debug("activity: +1 message for %s", key)
    except Exception as exc:  # noqa: BLE001
        logger.error("activity_tracker.record_group_message failed: %s", exc)


def count_since_last_send(chat_id: int | str) -> int:
    """
    Return the number of messages received in *chat_id* since the last
    time the automation sent to it.

    Returns ``999`` (a large sentinel) when there is no send history yet,
    so the very first scheduled send to a new group is always allowed.
    On any DB error, also returns ``999`` to fail open rather than silently
    blocking sends. (Identical fail-open contract to the Signal version —
    999 is a sentinel, not a real count.)
    """
    try:
        key = _key(chat_id)
    except (TypeError, ValueError):
        return 999
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT sent_at FROM last_send WHERE chat_id = ?", (key,)
            ).fetchone()

            if row is None:
                logger.debug(
                    "activity: no send history for %s — allowing send.", key
                )
                return 999  # Sentinel: no history → allow

            count = conn.execute(
                "SELECT COUNT(*) FROM group_messages "
                "WHERE chat_id = ? AND received_at > ?",
                (key, row[0]),
            ).fetchone()[0]

            logger.debug("activity: %d messages since last send for %s", count, key)
            return count
    except Exception as exc:  # noqa: BLE001
        logger.error("activity_tracker.count_since_last_send failed: %s", exc)
        return 999  # Fail open


def record_send(chat_id: int | str) -> None:
    """
    Stamp the current UTC time as the last-send time for *chat_id*.
    Call this immediately after a successful send so the next scheduled
    send counts only messages received *after* this point.
    """
    try:
        key = _key(chat_id)
    except (TypeError, ValueError):
        return
    try:
        with _connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO last_send (chat_id, sent_at) "
                "VALUES (?, datetime('now'))",
                (key,),
            )
        logger.debug("activity: last_send updated for %s", key)
    except Exception as exc:  # noqa: BLE001
        logger.error("activity_tracker.record_send failed: %s", exc)


def record_dm_sender(chat_id: int | str, name: str = "") -> None:
    """Remember that *chat_id* sent us a direct message (metadata only)."""
    try:
        key = _key(chat_id)
    except (TypeError, ValueError):
        return
    try:
        with _connect() as conn:
            conn.execute(
                "INSERT INTO dm_senders (number, name, last_seen) VALUES (?, ?, datetime('now')) "
                "ON CONFLICT(number) DO UPDATE SET name = excluded.name, last_seen = excluded.last_seen",
                (key, name or ""),
            )
    except Exception as exc:  # noqa: BLE001
        logger.error("activity_tracker.record_dm_sender failed: %s", exc)


def purge() -> None:
    """Forget DM senders not seen for 24 h, and group messages at or before
    their group's last send (the threshold never counts those again). Groups
    that never get a send keep a week of counts, not everything since install."""
    try:
        with _connect() as conn:
            conn.execute("DELETE FROM dm_senders WHERE last_seen < datetime('now', '-1 day')")
            conn.execute(
                "DELETE FROM group_messages WHERE received_at <= "
                "(SELECT sent_at FROM last_send l WHERE l.chat_id = group_messages.chat_id)"
            )
            # ponytail: fixed 8 days covers weekly slots; tie it to the schedule if a slot ever gaps longer
            conn.execute("DELETE FROM group_messages WHERE received_at < datetime('now', '-8 days')")
    except sqlite3.Error as exc:
        logger.warning("Activity purge failed: %s", type(exc).__name__)
