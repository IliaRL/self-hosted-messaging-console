"""The last day (or keep_hours) of direct and group messages, for the console's Chats tab.

This is the one place message text is kept. Rows older than KEEP_SECONDS are
deleted on every write and by purge(), which the runner calls every loop tick,
so nothing outlives KEEP_SECONDS: 24 h, or config.json "keep_hours" (see
set_keep_hours). One exception: a direct message you haven't opened in the
console yet (seen_at unset) stays until you do, for at most UNSEEN_KEEP_SECONDS,
so nothing goes unread just because the day ran out. Identical in both
automation repos.

The console only reads this file. Message text must never go to a log line, so
failures log the exception type and nothing else.
"""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

logger = logging.getLogger(__name__)

DB_PATH = Path("logs/messages.db")
MEDIA_DIR = Path("logs/media")   # one <token>/<name> folder per photo/video/file
KEEP_SECONDS = 24 * 3600         # set_keep_hours() changes it at startup
KEEP_HOURS_MAX = 7 * 24          # the console offers 1 hour to 7 days
MEDIA_MAX = 50 * 1024 * 1024     # bigger files keep only their 📎 label
UNSEEN_KEEP_SECONDS = 30 * 86400 # an unopened direct message, at the most

# What a purge deletes: past KEEP_SECONDS, except direct messages to you that
# you haven't opened, which go at UNSEEN_KEEP_SECONDS. Args: (cutoff, unseen cutoff).
_EXPIRED = "ts < ? AND (seen_at IS NOT NULL OR dir != 'in' OR type = 'group' OR ts < ?)"


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=5)
    conn.execute("PRAGMA secure_delete=ON")  # purged text is overwritten on disk, not just unlinked
    conn.execute(
        "CREATE TABLE IF NOT EXISTS messages ("
        " ts REAL NOT NULL,"         # unix seconds
        " chat TEXT NOT NULL,"       # number / chat id / secret chat id / group id
        " type TEXT NOT NULL,"       # dm | secret | group
        " name TEXT NOT NULL DEFAULT '',"  # the person, or the group's name
        " dir TEXT NOT NULL,"        # in | out | note
        " text TEXT NOT NULL,"
        " mid TEXT)"                 # platform message id, for de-duplication
    )
    # The same message can reach us twice (sent from the console, then echoed
    # back as an outgoing event). NULL mids never collide.
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS messages_mid ON messages(chat, mid)")
    conn.execute("CREATE TABLE IF NOT EXISTS seen_marks (chat TEXT PRIMARY KEY, mid INTEGER NOT NULL)")
    # Added later; a file from before gets them the first time it is opened.
    have = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    for col, decl in _LATER:
        if col not in have:
            conn.execute(f"ALTER TABLE messages ADD COLUMN {col} {decl}")
    return conn


_LATER = (
    ("quote", "TEXT"),        # mid of the message this one replies to
    ("react_me", "TEXT"),     # your reaction to it ('' or NULL = none)
    ("react_them", "TEXT"),   # theirs
    ("edited", "INTEGER NOT NULL DEFAULT 0"),
    ("file", "TEXT"),         # <token>/<name> under MEDIA_DIR, for the console to show
    ("sender", "TEXT"),       # who wrote it, in a group
    ("sender_id", "TEXT"),    # their number / user id, so the console can message them
    ("delivered_at", "REAL"), # when it reached them (Signal only; Telegram doesn't say)
    ("read_at", "REAL"),      # when they read it
    ("seen_at", "REAL"),      # when you opened it in the console (incoming direct messages)
)


def set_keep_hours(hours) -> None:
    """How long messages and their files are kept, from config.json "keep_hours"
    (whole hours, 1 to KEEP_HOURS_MAX). Missing or not a number: a day."""
    global KEEP_SECONDS
    if isinstance(hours, bool) or not isinstance(hours, (int, float)):
        hours = 24
    KEEP_SECONDS = int(min(max(hours, 1), KEEP_HOURS_MAX)) * 3600


def keep_file(name: str, data: bytes | None = None, src: Path | None = None) -> str | None:
    """Save a message's photo/video/file (bytes, or a copy of *src*) for KEEP_SECONDS
    and return the reference add() stores, or None. Same lifetime as the text."""
    name = "".join(ch for ch in os.path.basename(str(name or "").replace("\\", "/")) if ch.isprintable()).strip()
    name = name if name not in ("", ".", "..") else "file"
    try:
        size = len(data) if data is not None else src.stat().st_size
        if not size or size > MEDIA_MAX:
            return None
        token = secrets.token_hex(16)
        folder = MEDIA_DIR / token
        folder.mkdir(parents=True, mode=0o700)
        os.chmod(MEDIA_DIR, 0o700)
        if data is not None:
            (folder / name).write_bytes(data)
        else:
            shutil.copyfile(src, folder / name)
        return f"{token}/{name}"
    except (OSError, AttributeError) as exc:
        logger.warning("Could not keep a file for the console: %s", type(exc).__name__)
        return None


def _drop_files(refs) -> None:
    for ref in refs:
        if ref:
            shutil.rmtree(MEDIA_DIR / str(ref).split("/")[0], ignore_errors=True)


def _cutoffs(now: float) -> tuple[float, float]:
    return now - KEEP_SECONDS, now - max(UNSEEN_KEEP_SECONDS, KEEP_SECONDS)


def add(chat, type_: str, name: str, direction: str, text: str, mid=None, quote=None, file=None,
        sender=None, ts=None, sender_id=None) -> bool:
    """Keep one message; *ts* is when it was sent, if not just now (one
    fetched later). False if it was already kept (or could not be)."""
    now = time.time()
    try:
        with closing(_connect()) as conn, conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO messages (ts, chat, type, name, dir, text, mid, quote, file, sender, sender_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ts or now, str(chat), type_, name or "", direction, text,
                 None if mid is None else str(mid), None if quote is None else str(quote), file, sender,
                 None if sender_id is None else str(sender_id)),
            )
            if not cur.rowcount:
                _drop_files([file])  # a duplicate (echo of our own send) keeps the first copy
            conn.execute(f"DELETE FROM messages WHERE {_EXPIRED}", _cutoffs(now))
            return bool(cur.rowcount)
    except sqlite3.Error as exc:
        logger.warning("Could not save a message for the console: %s", type(exc).__name__)
        _drop_files([file])
        return False


def known(chat) -> bool:
    """True if *chat* has any message kept."""
    try:
        with closing(_connect()) as conn:
            return conn.execute("SELECT 1 FROM messages WHERE chat = ? LIMIT 1", (str(chat),)).fetchone() is not None
    except sqlite3.Error:
        return False


def name_of(chat) -> str:
    """Last known display name for *chat*, or ''."""
    try:
        with closing(_connect()) as conn:
            row = conn.execute(
                "SELECT name FROM messages WHERE chat = ? AND name != '' ORDER BY ts DESC LIMIT 1",
                (str(chat),),
            ).fetchone() or conn.execute(  # someone first messaged from a group: their name there
                "SELECT sender FROM messages WHERE sender_id = ? AND sender != '' ORDER BY ts DESC LIMIT 1",
                (str(chat),),
            ).fetchone()
    except sqlite3.Error:
        return ""
    return row[0] if row else ""


def get(chat, mid) -> dict | None:
    """One stored message as a dict, or None (unknown, or gone after KEEP_SECONDS)."""
    try:
        with closing(_connect()) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM messages WHERE chat = ? AND mid = ?", (str(chat), str(mid))).fetchone()
    except sqlite3.Error:
        return None
    return dict(row) if row else None


def _change(sql: str, args: tuple) -> None:
    try:
        with closing(_connect()) as conn, conn:
            conn.execute(sql, args)
    except sqlite3.Error as exc:
        logger.warning("Could not update a message for the console: %s", type(exc).__name__)


def fill_sender_ids(chat, ids: dict) -> None:
    """Give a group's messages kept without a sender id one, by sender name
    ({name: id}). Only rows that have none; an id that came with the message wins."""
    for name, sid in ids.items():
        _change("UPDATE messages SET sender_id = ? WHERE chat = ? AND type = 'group' AND sender = ?"
                " AND sender_id IS NULL", (str(sid), str(chat), name))


def react(chat, mid, emoji: str, mine: bool) -> None:
    """Set your reaction (mine) or theirs on a stored message; '' clears it."""
    col = "react_me" if mine else "react_them"
    _change(f"UPDATE messages SET {col} = ? WHERE chat = ? AND mid = ?", (emoji or "", str(chat), str(mid)))


def edit(chat, mid, text: str) -> None:
    _change("UPDATE messages SET text = ?, edited = 1 WHERE chat = ? AND mid = ?", (text, str(chat), str(mid)))


DELETED = "🚫 This message was deleted"
_THEIRS = "dir = 'in' AND type != 'group'"   # a direct message to you


def remove(chat, mid, placeholder: bool = True) -> None:
    """Forget a message deleted for everyone, and its file. chat=None matches
    direct or small-group chat (Telegram doesn't say which one a deletion was in;
    their message ids are unique across them). A direct message to you stays
    as the DELETED placeholder, its text and file gone: it already raised an
    alert, and an alert with nothing in Chats looks like a lost message. One
    you delete from the console (placeholder=False) goes entirely."""
    where, args = ("type IN ('dm', 'group') AND mid = ?", (str(mid),)) if chat is None else ("chat = ? AND mid = ?", (str(chat), str(mid)))
    try:
        with closing(_connect()) as conn, conn:
            _drop_files(r[0] for r in conn.execute(f"SELECT file FROM messages WHERE {where}", args).fetchall())
            if placeholder:
                conn.execute(f"UPDATE messages SET text = ?, file = NULL, quote = NULL, react_me = NULL,"
                             f" react_them = NULL, edited = 0 WHERE {where} AND {_THEIRS}", (DELETED, *args))
                where += f" AND NOT ({_THEIRS})"
            conn.execute(f"DELETE FROM messages WHERE {where}", args)
    except sqlite3.Error as exc:
        logger.warning("Could not update a message for the console: %s", type(exc).__name__)


def receipt(chats, mids, when: float, read: bool) -> None:
    """A Signal receipt: one person (*chats* holds their number and uuid) got or
    read your direct messages *mids*. The first time wins. Group sends are left
    out: one row can't say which of its members read it."""
    col = "read_at" if read else "delivered_at"
    chats, mids = [str(c) for c in chats if c], [str(m) for m in mids]
    if chats and mids:
        _change(f"UPDATE messages SET {col} = COALESCE({col}, ?) WHERE type = 'dm' AND dir = 'out'"
                f" AND chat IN ({','.join('?' * len(chats))}) AND mid IN ({','.join('?' * len(mids))})",
                (when, *chats, *mids))


def read_through(chat, when: float, mid=None, ts=None) -> None:
    """Telegram: they have read everything you sent in *chat* up to message id
    *mid*, or, in a secret chat (no ordered ids), up to the time *ts*."""
    where, limit = ("CAST(mid AS INTEGER) <= ?", int(mid)) if mid is not None else ("ts <= ?", ts)
    _change(f"UPDATE messages SET read_at = ? WHERE chat = ? AND dir = 'out' AND read_at IS NULL"
            f" AND type IN ('dm', 'secret') AND {where}", (when, str(chat), limit))


def seen(marks: dict) -> None:
    """You opened these chats in the console: {chat: ts of the newest message
    you saw}. Their incoming messages up to then may now go at KEEP_SECONDS,
    and the newest message id is remembered (seen_marks: ids only, no text)
    so a later unread check on Telegram doesn't bring them back."""
    now = time.time()
    try:
        with closing(_connect()) as conn, conn:
            for chat, ts in marks.items():
                where = "chat = ? AND dir = 'in' AND type != 'group' AND seen_at IS NULL AND ts <= ?"
                args = (str(chat), float(ts))
                mids = [r[0] for r in conn.execute(f"SELECT mid FROM messages WHERE {where} AND type = 'dm'", args)]
                conn.execute(f"UPDATE messages SET seen_at = ? WHERE {where}", (now, *args))
                nums = [int(m) for m in mids if m and str(m).isdigit()]
                if nums:
                    conn.execute("INSERT INTO seen_marks (chat, mid) VALUES (?, ?) ON CONFLICT(chat)"
                                 " DO UPDATE SET mid = max(mid, excluded.mid)", (str(chat), max(nums)))
    except (sqlite3.Error, TypeError, ValueError) as exc:
        logger.warning("Could not mark messages seen: %s", type(exc).__name__)


def seen_mid(chat) -> int:
    """The newest message id you've opened in *chat* (0 if none)."""
    try:
        with closing(_connect()) as conn:
            row = conn.execute("SELECT mid FROM seen_marks WHERE chat = ?", (str(chat),)).fetchone()
            return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0


def purge() -> None:
    now = time.time()
    cutoff = now - KEEP_SECONDS
    keep = set()
    try:
        with closing(_connect()) as conn, conn:
            conn.execute(f"DELETE FROM messages WHERE {_EXPIRED}", _cutoffs(now))
            # unopened messages past the cutoff keep their files too
            keep = {str(r[0]).split("/")[0] for r in
                    conn.execute("SELECT file FROM messages WHERE ts < ? AND file IS NOT NULL", (cutoff,))}
    except sqlite3.Error as exc:
        logger.warning("Could not purge old messages: %s", type(exc).__name__)
    # Files go by age on disk too, so one whose row was never written still goes.
    for folder in MEDIA_DIR.glob("*") if MEDIA_DIR.is_dir() else ():
        try:
            if folder.name not in keep and folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass
