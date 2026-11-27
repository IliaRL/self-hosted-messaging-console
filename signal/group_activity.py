"""
group_activity.py — Track incoming group message counts to gate scheduled sends.

Two separate processes (main.py and receive_monitor.py) share this module.
SQLite with WAL mode is used as the shared state store — it is safe for
concurrent reads and writes from multiple processes without extra locking.

Schema
------
group_messages  — one row per incoming group message (group_id, received_at)
last_send       — one row per group, updated each time we send to it

Usage
-----
receive_monitor  → record_group_message(group_id)
main / scheduler → count_since_last_send(group_id)   before sending
                   record_send(group_id)              after a successful send
"""

from __future__ import annotations

import base64
import binascii
import logging
import sqlite3
from pathlib import Path

logger = logging.getLogger(__name__)

DB_PATH = Path("logs/group_activity.db")


# ── Internal helpers ───────────────────────────────────────────────────────────

def _connect() -> sqlite3.Connection:
    """Open a WAL-mode connection to the activity database."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA secure_delete=ON")  # deleted rows are overwritten, not left in free pages
    return conn


def _normalize(group_id: str) -> str:
    """
    Return a canonical ``group.<single-base64>`` key for *group_id*.

    The Signal REST API (``GET /v1/groups``, used by ``list_groups.py`` and
    stored in ``config.json``) returns group IDs as ``group.`` followed by
    **double** base64 — i.e. ``base64(base64(raw_master_key))``.  The
    WebSocket (``/v1/receive/<number>``) delivers ``groupInfo.groupId`` as
    plain **single** base64 of the same raw master key, without the
    ``group.`` prefix.

    ``record_group_message`` receives the WebSocket (single) form, while
    ``count_since_last_send`` / ``record_send`` receive the config (double)
    form.  Both must resolve to the *same* DB key or the activity count never
    sees the messages a group has received.  Reducing both to the
    single-encoded form does that; the old prefix-only logic left the two
    encodings unmatched, so the count was permanently 0 and every scheduled
    send was gated off.
    """
    body = group_id[len("group."):] if group_id.startswith("group.") else group_id
    return f"group.{_to_single_base64(body)}"


def _to_single_base64(body: str) -> str:
    """Return *body* reduced to a single base64 layer (undo double-encoding)."""
    try:
        once = base64.b64decode(body, validate=True)
        text = once.decode("ascii")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        # Not valid base64, or already single-encoded (raw non-ASCII bytes).
        return body
    # `once` is printable ASCII; if it is itself valid base64, the input was
    # double-encoded — return the inner (single) layer.
    try:
        base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return body
    return text


# ── Public API ─────────────────────────────────────────────────────────────────

def init_db() -> None:
    """Create the tables and indexes if they do not already exist."""
    try:
        with _connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS group_messages (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id    TEXT NOT NULL,
                    received_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE INDEX IF NOT EXISTS idx_gm_group_id
                    ON group_messages (group_id, received_at);

                CREATE TABLE IF NOT EXISTS last_send (
                    group_id TEXT PRIMARY KEY,
                    sent_at  TEXT NOT NULL DEFAULT (datetime('now'))
                );

                -- Who has DM'd us and when, so the console can offer a reply
                -- picker. Deliberately NO message column: storing bodies would
                -- turn this file into a transcript of private conversations.
                CREATE TABLE IF NOT EXISTS dm_senders (
                    number    TEXT PRIMARY KEY,
                    name      TEXT NOT NULL DEFAULT '',
                    last_seen TEXT NOT NULL DEFAULT (datetime('now'))
                );
            """)
        logger.debug("group_activity DB initialised at %s", DB_PATH)
    except Exception as exc:  # noqa: BLE001
        logger.error("group_activity.init_db failed: %s", exc)


def record_group_message(group_id: str) -> None:
    """
    Record one incoming message for *group_id*.
    Called by receive_monitor.py for every message arriving in a group.
    """
    gid = _normalize(group_id)
    try:
        with _connect() as conn:
            conn.execute(
                "INSERT INTO group_messages (group_id) VALUES (?)", (gid,)
            )
        logger.debug("group_activity: +1 message for %s", gid)
    except Exception as exc:  # noqa: BLE001
        logger.error("group_activity.record_group_message failed: %s", exc)


def count_since_last_send(group_id: str) -> int:
    """
    Return the number of messages received in *group_id* since the last
    time the automation sent to it.

    Returns ``999`` (a large sentinel) when there is no send history yet,
    so the very first scheduled send to a new group is always allowed.
    On any DB error, also returns ``999`` to fail open rather than silently
    blocking sends.
    """
    gid = _normalize(group_id)
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT sent_at FROM last_send WHERE group_id = ?", (gid,)
            ).fetchone()

            if row is None:
                logger.debug(
                    "group_activity: no send history for %s — allowing send.", gid
                )
                return 999  # Sentinel: no history → allow

            count = conn.execute(
                "SELECT COUNT(*) FROM group_messages "
                "WHERE group_id = ? AND received_at > ?",
                (gid, row[0]),
            ).fetchone()[0]

            logger.debug(
                "group_activity: %d messages since last send for %s", count, gid
            )
            return count
    except Exception as exc:  # noqa: BLE001
        logger.error("group_activity.count_since_last_send failed: %s", exc)
        return 999  # Fail open


def record_send(group_id: str) -> None:
    """
    Stamp the current UTC time as the last-send time for *group_id*.
    Call this immediately after a successful send so the next scheduled
    send counts only messages received *after* this point.
    """
    gid = _normalize(group_id)
    try:
        with _connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO last_send (group_id, sent_at) "
                "VALUES (?, datetime('now'))",
                (gid,),
            )
        logger.debug("group_activity: last_send updated for %s", gid)
    except Exception as exc:  # noqa: BLE001
        logger.error("group_activity.record_send failed: %s", exc)


def record_dm_sender(number: str, name: str = "") -> None:
    """Remember that *number* sent us a direct message, just now.

    Metadata only — the message body is never passed in or stored. This exists
    so the console can list "people who recently messaged you" without anything
    having to keep a copy of what they said.
    """
    if not number or number == "Unknown":
        return
    try:
        with _connect() as conn:
            conn.execute(
                """
                INSERT INTO dm_senders (number, name, last_seen)
                VALUES (?, ?, datetime('now'))
                ON CONFLICT(number) DO UPDATE SET
                    last_seen = datetime('now'),
                    -- keep a previously known name if this envelope has none
                    name = CASE WHEN excluded.name != '' THEN excluded.name ELSE dm_senders.name END
                """,
                (number, name or ""),
            )
    except Exception as exc:  # noqa: BLE001
        logger.error("group_activity.record_dm_sender failed: %s", exc)


def recent_dm_senders(limit: int = 30) -> list[dict]:
    """Most recent DM senders, newest first. Metadata only."""
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT number, name, last_seen FROM dm_senders "
                "ORDER BY last_seen DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [{"number": r[0], "name": r[1], "last_seen": r[2]} for r in rows]
    except Exception as exc:  # noqa: BLE001
        logger.error("group_activity.recent_dm_senders failed: %s", exc)
        return []


def purge() -> None:
    """Forget DM senders not seen for 24 h, and group messages at or before
    their group's last send (the threshold never counts those again). Groups
    that never get a send keep a week of counts, not everything since install."""
    try:
        with _connect() as conn:
            conn.execute("DELETE FROM dm_senders WHERE last_seen < datetime('now', '-1 day')")
            conn.execute(
                "DELETE FROM group_messages WHERE received_at <= "
                "(SELECT sent_at FROM last_send l WHERE l.group_id = group_messages.group_id)"
            )
            # ponytail: fixed 8 days covers weekly slots; tie it to the schedule if a slot ever gaps longer
            conn.execute("DELETE FROM group_messages WHERE received_at < datetime('now', '-8 days')")
    except sqlite3.Error as exc:
        logger.warning("Activity purge failed: %s", type(exc).__name__)
