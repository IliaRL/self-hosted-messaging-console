"""Talking to a running automation: requests in, history and chat lists out.

Requests ("send now", "test", "reply") are files the automation picks up from
its control/ directory within ~15 s (policy.take_control_requests). They are
written through Host.write — over ssh that is stdin, never a command-line
argument — and hold ids and a slot number. Only a reply carries text, and the
automation deletes the file before sending.
"""

from __future__ import annotations

import json
from datetime import date
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time

from . import linkinfo, paths
from .hosts import LocalHost, _sq

KINDS = ("now", "test", "reply", "secret", "expire", "react", "edit", "delete", "join", "preview", "seen", "unread", "find", "captcha")
ACTIONS = ("react", "edit", "delete")  # on one message, named by its platform id (mid)
GROUP_INVITE = re.compile(r"\A(?:https|sgnl)://signal\.group/#[A-Za-z0-9_-]+\Z")  # as static/links.js marks them
# What Signal's captcha page gives ("Open Signal" link), with or without its scheme
CAPTCHA = re.compile(r"\A(?:signalcaptcha://)?[A-Za-z0-9._-]{20,8000}\Z")
MID = re.compile(r"\A\d{1,20}\Z")  # Telegram message id / Signal timestamp
FILE_MAX = 50 * 1024 * 1024   # both apps take more; this keeps the server disk safe
FILE_REF = re.compile(r"\A[0-9a-f]{32}/[^/\\]+\Z")  # <token>/<name>, as policy.chat_file reads it
IMAGES = (".jpg", ".jpeg", ".png", ".gif", ".webp")  # all a Telegram secret chat can carry here
# What can go together in one reply (a Telegram album takes no other files)
ALBUM = IMAGES + (".heic", ".mp4", ".mov", ".m4v", ".webm")
FILES_MAX = 10            # one Signal message or Telegram album
HISTORY_FILE = "logs/sends.jsonl"
CHATS_FILE = "logs/chats.json"
MESSAGES_DB = "logs/messages.db"
KEEP_SECONDS = 24 * 3600  # matches the automations' message_store
SEEN_MAX = 1000           # chats in one "seen" request


class NotSupported(Exception):
    """The automation on that host predates the feature."""


def request(host, platform: str, req: dict, features: list[str]) -> str:
    kind = req.get("kind")
    if kind not in KINDS:
        raise ValueError("kind")
    if "control" not in features:
        raise NotSupported("the automation on that machine needs updating to take requests")
    # Signal replies, secret chats and timers are handled by the runner since
    # "conversations"; a Telegram reply into a secret chat needs it too, or an
    # old runner would send the text to the wrong chat.
    new = kind in ("secret", "expire") or (kind == "reply" and (platform == "signal" or req.get("type") == "secret"))
    if new and "conversations" not in features:
        raise NotSupported("the automation on that machine needs updating for chats")
    if (kind == "secret" and platform != "telegram") or (kind == "expire" and platform != "signal"):
        raise ValueError("kind")
    if kind == "seen":
        # Chats you opened, {chat: ts of the newest message you saw}: the
        # automation may then wipe them at keep_hours (unopened ones it keeps).
        marks = req.get("marks")
        if not isinstance(marks, dict) or not 0 < len(marks) <= SEEN_MAX or not all(
                isinstance(k, str) and 0 < len(k) <= 200 and type(v) in (int, float) for k, v in marks.items()):
            raise ValueError("marks")
        if "unread_keep" not in features:
            raise NotSupported("the automation on that machine needs updating to keep unread messages")
    if kind == "unread" and (platform != "telegram" or "unread_check" not in features):
        raise NotSupported("the automation on that machine needs updating to check Telegram for unread messages")
    if kind == "now" and not isinstance(req.get("slot"), int):
        raise ValueError("slot")
    if kind == "test" and not req.get("ids"):
        raise ValueError("ids")
    if kind == "preview":
        # What group links lead to, looked up by the Telegram automation (linkinfo.py)
        urls = req.get("urls")
        if platform != "telegram" or not isinstance(urls, list) or not 0 < len(urls) <= 20 \
                or not all(isinstance(u, str) and linkinfo.telegram_target(u) for u in urls):
            raise ValueError("urls")
        if "link_preview" not in features:
            raise NotSupported("the automation on that machine needs updating to look up links")
    if kind == "find":
        # Someone to start a chat with, looked up as the account (linkinfo.find)
        if not linkinfo.FIND[platform].match(str(req.get("query") or "")):
            raise ValueError("query")
        if "find_people" not in features:
            raise NotSupported("the automation on that machine needs updating to look people up")
    if kind == "captcha":
        # Signal's spam check on a first message to someone new (a 429 that wants one)
        if platform != "signal" or not CAPTCHA.match(str(req.get("captcha") or "")):
            raise ValueError("captcha")
        if "captcha" not in features:
            raise NotSupported("the automation on that machine needs updating to pass on a captcha")
    if kind in ("reply", "secret", "expire", "join", "captcha") + ACTIONS and not str(req.get("to") or "").strip():
        raise ValueError("to")
    if kind == "join":
        # A link anyone in a group can post: only ever a real invite of that app.
        url = str(req.get("url") or "")
        if not (GROUP_INVITE.match(url) if platform == "signal" else linkinfo.telegram_target(url)):
            raise ValueError("url")
        if "group_join" not in features:
            raise NotSupported("the automation on that machine needs updating to join groups")
    if kind in ACTIONS or req.get("quote") is not None:
        if "chat_actions" not in features:
            raise NotSupported("the automation on that machine needs updating for reactions, edits and deletes")
        if req.get("type", "dm") != "dm":
            raise ValueError("type (not in a secret chat)")
        if not MID.match(str(req.get("mid" if kind in ACTIONS else "quote"))):
            raise ValueError("mid")
    emoji = req.get("emoji", "")
    if kind == "react" and (not isinstance(emoji, str) or len(emoji) > 16):
        raise ValueError("emoji")
    if kind == "edit" and not str(req.get("text") or "").strip():
        raise ValueError("text")
    ref, refs = req.get("file"), req.get("files")
    if ref is not None and refs is not None:
        raise ValueError("file or files, not both")
    if refs is not None:
        # several photos and videos in one send (an album)
        if kind != "reply" or not isinstance(refs, list) or not 0 < len(refs) <= FILES_MAX \
                or not all(isinstance(r, str) and FILE_REF.match(r) for r in refs):
            raise ValueError("files")
        if len(refs) > 1 and not all(r.lower().endswith(ALBUM) for r in refs):
            raise ValueError("files (several go together only as photos and videos)")
        if "chat_albums" not in features:
            raise NotSupported("the automation on that machine needs updating to send several files at once")
    for r in refs or ([ref] if ref is not None else []):
        if kind != "reply" or not isinstance(r, str) or not FILE_REF.match(r):
            raise ValueError("file")
        if "chat_files" not in features:
            raise NotSupported("the automation on that machine needs updating to send files")
        if req.get("type") == "secret" and not r.lower().endswith(IMAGES):
            raise ValueError("file (a secret chat takes photos only)")
    if kind == "reply" and not str(req.get("text") or "").strip() and not ref and not refs:
        raise ValueError("text")
    if kind == "reply" and req.get("type", "dm") not in ("dm", "secret"):
        raise ValueError("type")
    seconds = req.get("seconds")
    if kind == "expire" and (not isinstance(seconds, int) or isinstance(seconds, bool) or seconds < 0):
        raise ValueError("seconds")

    body = {k: req[k] for k in ("kind", "slot", "ids", "to", "text", "type", "seconds", "file", "files", "mid", "emoji", "quote", "url", "urls", "marks", "voice", "query", "captcha")
            if k in req}
    control = f"{paths.repo_path(platform, host.name)}/control"
    host.run(f"mkdir -p {_sq(control)}")
    name = f"{kind}-{time.time_ns()}.json"
    host.write(f"{control}/{name}", json.dumps(body, ensure_ascii=False).encode("utf-8"))
    return name


def chat_file(host, platform: str, filename: str, data: bytes, features: list[str]) -> str:
    """Stage an upload for a chat reply at control/files/<token>/<name> and
    return the reference the reply carries. The automation deletes it as soon
    as it is sent, and retention.sh clears any left behind."""
    if "chat_files" not in features:
        raise NotSupported("the automation on that machine needs updating to send files")
    name = os.path.basename((filename or "").replace("\\", "/")).strip()
    name = "".join(ch for ch in name if ch.isprintable())
    if name in ("", ".", "..") or not data or len(data) > FILE_MAX:
        raise ValueError("file")
    token = secrets.token_hex(16)
    files = f"{paths.repo_path(platform, host.name)}/control/files"
    host.run(f"mkdir -p {_sq(files + '/' + token)} && chmod 700 {_sq(files)}")
    host.write(f"{files}/{token}/{name}", data)
    return f"{token}/{name}"


# A recorded voice message, in the format each app plays as a voice note:
# Telegram wants Ogg Opus, Signal AAC (what an iPhone records already).
VOICE = {"telegram": (".ogg", ["-c:a", "libopus", "-b:a", "32k"]),
         "signal": (".m4a", ["-c:a", "aac", "-b:a", "64k"])}


def voice_note(platform: str, filename: str, data: bytes) -> tuple[str, bytes]:
    """Convert a browser recording for *platform* with ffmpeg. Without ffmpeg,
    or if it fails, the recording goes as it is (it still plays as a file)."""
    ext, codec = VOICE[platform]
    if filename.lower().endswith(ext) or not shutil.which("ffmpeg"):
        return filename, data
    with tempfile.TemporaryDirectory() as tmp:
        src, out = os.path.join(tmp, "in"), os.path.join(tmp, "voice" + ext)
        with open(src, "wb") as f:
            f.write(data)
        try:
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", src, "-vn", "-ac", "1", *codec, out],
                           check=True, capture_output=True, timeout=60)
            with open(out, "rb") as f:
                return os.path.splitext(filename)[0] + ext, f.read()
        except (OSError, subprocess.SubprocessError):
            return filename, data


MEDIA_DIR = "logs/media"   # message_store.keep_file: <token>/<name>, gone after 24 h
# Shown in the page; anything else (svg, html, pdf…) only downloads, so a
# file someone sends you can never run script on the console's origin.
INLINE = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
          ".webp": "image/webp", ".heic": "image/heic", ".mp4": "video/mp4", ".mov": "video/quicktime",
          ".m4v": "video/mp4", ".webm": "video/webm",
          # voice notes: Telegram sends Ogg Opus, Signal AAC
          ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg", ".m4a": "audio/mp4",
          ".aac": "audio/aac", ".mp3": "audio/mpeg", ".wav": "audio/wav"}


def media_path(host, platform: str, ref: str) -> str:
    """Where a chat message's kept file is, or ValueError for a bad reference."""
    if not isinstance(ref, str) or not FILE_REF.match(ref) or ref.endswith(("/.", "/..")):
        raise ValueError("file")
    return f"{paths.repo_path(platform, host.name)}/{MEDIA_DIR}/{ref}"


def history(host, platform: str, lines: int = 400) -> list[dict]:
    path = f"{paths.repo_path(platform, host.name)}/{HISTORY_FILE}"
    rc, out = host.run(f"tail -n {int(lines)} {_sq(path)} 2>/dev/null")
    if rc != 0:
        return []
    rows = []
    for line in out.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append({k: row.get(k) for k in ("at", "slot", "id", "name", "outcome")})
    return rows


HEALTH_FILE = "logs/health.json"


def health(host, platform: str) -> dict:
    """Counts the automation keeps for the Service tab: ntfy alerts sent today
    and, for Telegram, established secret chats. Nothing else is passed on."""
    try:
        data = json.loads(host.read(f"{paths.repo_path(platform, host.name)}/{HEALTH_FILE}").decode("utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    alerts = data.get("alerts") if isinstance(data.get("alerts"), dict) else {}
    today = alerts.get(date.today().isoformat())
    secret = data.get("secret_chats")
    check = data.get("unread_check") if isinstance(data.get("unread_check"), dict) else {}
    ear = data.get("listener") if isinstance(data.get("listener"), dict) else {}
    num = lambda v: v if type(v) in (int, float) else None  # noqa: E731
    return {"alerts_today": today if type(today) is int else None,
            "secret_chats": secret if type(secret) is int else None,
            # the last "Check Telegram": when, and how many it found (or why it failed)
            "unread_check": {"at": check.get("at") if type(check.get("at")) in (int, float) else None,
                             "found": check.get("found") if type(check.get("found")) is int else None,
                             "failed": bool(check.get("failed"))} if check else None,
            # Signal's message listener: connected or not since when, and when it last heard anything
            "listener": {"up": ear.get("up") is True, "since": num(ear.get("since")), "heard": num(ear.get("heard"))}
            if ear else None}


def chats(host, platform: str) -> dict:
    try:
        data = json.loads(host.read(f"{paths.repo_path(platform, host.name)}/{CHATS_FILE}").decode("utf-8"))
    except (OSError, ValueError):
        return {"updated_at": None, "chats": []}
    text = lambda v: v if isinstance(v, str) else ""  # noqa: E731 — a non-text name broke the picker's sort
    return {
        "updated_at": data.get("updated_at"),
        "post_known": data.get("post_known") is True,   # an older automation's list doesn't say
        "chats": [
            {"id": c.get("id"), "name": text(c.get("name")), "type": c.get("type") or "group",
             "sub": text(c.get("sub")), "broadcast": c.get("broadcast") is True,
             "members": c.get("members") if type(c.get("members")) is int else None,
             "invite": text(c.get("invite")),
             # why the account can't post there: admins-only, not-member, restricted
             "post": text(c.get("post"))}
            for c in data.get("chats", []) if isinstance(c, dict) and c.get("id") is not None
        ],
    }


_SENDERS_SCRIPT = r"""
import json, sqlite3, sys
try:
    conn = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True, timeout=5)
    rows = conn.execute("SELECT number, name, last_seen FROM dm_senders ORDER BY last_seen DESC LIMIT 30").fetchall()
except sqlite3.Error:
    rows = []
print(json.dumps([{"number": r[0], "name": r[1], "last_seen": r[2]} for r in rows]))
"""

_SENDERS_DB = {"signal": "logs/group_activity.db", "telegram": "logs/activity.db"}

# Read-only, and filtered to the last 24 h here too, so the page never shows
# a row the runner just hasn't purged yet. SELECT * because an automation from
# before chat_actions has no quote/reaction/edited columns yet.
_MESSAGES_SCRIPT = r"""
import json, sqlite3, sys, time
try:
    conn = sqlite3.connect("file:logs/messages.db?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    since, chat = time.time() - int(sys.argv[1]), sys.argv[2] if len(sys.argv) > 2 else ""
    limit = int(sys.argv[3]) if len(sys.argv) > 3 else 0
    # a direct message you haven't opened is kept past the window (message_store)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
    kept = "(ts > ? OR (seen_at IS NULL AND dir = 'in' AND type != 'group'))" if "seen_at" in cols else "ts > ?"
    if chat and limit > 0:   # an open group: its newest messages; "Show earlier" asks for more
        rows = [dict(r) for r in conn.execute(f"SELECT * FROM (SELECT * FROM messages WHERE {kept} AND chat = ?"
                                              " ORDER BY ts DESC LIMIT ?) ORDER BY ts", (since, chat, limit))]
    elif chat:
        rows = [dict(r) for r in conn.execute(f"SELECT * FROM messages WHERE {kept} AND chat = ? ORDER BY ts", (since, chat))]
    else:
        rows = [dict(r) for r in conn.execute(f"SELECT * FROM messages WHERE {kept} ORDER BY ts", (since,))]
except sqlite3.Error:
    rows, chat = [], ""
keep = ("ts", "chat", "type", "name", "dir", "text", "mid", "quote", "react_me", "react_them", "edited", "file",
        "sender", "sender_id", "delivered_at", "read_at")
slim = ("ts", "chat", "type", "name", "dir")
# The list: group rows are most of the bytes, so all but each group's newest
# carry only what sorting and unread counts need; an open group asks for its own.
last = {} if chat else {r["chat"]: i for i, r in enumerate(rows) if r["type"] == "group"}
print(json.dumps([{k: r.get(k) for k in (slim if not chat and r["type"] == "group" and last.get(r["chat"]) != i else keep)}
                  for i, r in enumerate(rows)]))
"""


def _run_json(host, platform: str, script: str, *args: str, stdin: bytes | None = None) -> list:
    """Run a fixed read-only script in the repo on its own host; [] on any failure.
    Only *args* (a path, a number or a chat id, never message text) are on the
    command line; anything you typed goes on *stdin*."""
    repo = paths.repo_path(platform, host.name)
    cmd = f"cd {_sq(repo)} && python3 -c {_sq(script)} " + " ".join(_sq(a) for a in args)
    rc, out = host.run(cmd) if stdin is None else host.run(cmd, stdin=stdin)
    if rc != 0:
        return []
    try:
        data = json.loads(out.splitlines()[-1])
    except (ValueError, IndexError):
        return []
    return data if isinstance(data, list) else []


def senders(host, platform: str) -> list[dict]:
    """Who recently sent a direct message (metadata only), any host."""
    return _run_json(host, platform, _SENDERS_SCRIPT, _SENDERS_DB[platform])


def conversations(host, platform: str, keep_seconds: int = KEEP_SECONDS, chat: str = "", limit: int = 0) -> list[dict]:
    """Direct and group message rows the automation still keeps (24 h, or its
    config.json "keep_hours"), oldest first. Without *chat*, group rows other
    than each group's newest are slim (no text); with it, that chat's rows in full."""
    return _run_json(host, platform, _MESSAGES_SCRIPT, str(int(keep_seconds)), chat, str(max(0, int(limit))))


# Group messages kept in messages.db whose text has every word, any case,
# newest first. Read-only, inside the keep window like the thread. "back" is how
# many of that group's kept messages are this new or newer, so the page can
# load the thread far enough back to show it.
# ponytail: a full scan of the window per search (a day of busy groups is a few
# thousand rows, well under a second); an FTS index if windows grow to weeks of traffic.
_SEARCH_SCRIPT = r"""
import json, sqlite3, sys, time
q = json.loads(sys.stdin.read())
words, since, limit = [w.casefold() for w in q["q"].split()][:8], time.time() - q["keep"], q["limit"]
out, back = [], {}
try:
    conn = sqlite3.connect("file:logs/messages.db?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM messages WHERE type = 'group' AND ts > ? ORDER BY ts DESC", (since,))
    for r in rows if words else []:
        back[r["chat"]] = back.get(r["chat"], 0) + 1
        text = r["text"] if isinstance(r["text"], str) else ""
        low = text.casefold()
        if not all(w in low for w in words):
            continue
        # ponytail: casefold can change a string's length (ß -> ss), so the cut may sit a letter or two off
        a = max(0, low.find(words[0]) - 50)
        out.append({"ts": r["ts"], "chat": r["chat"], "name": r["name"], "dir": r["dir"], "mid": r["mid"],
                    "sender": r["sender"] if "sender" in r.keys() else None, "back": back[r["chat"]],
                    "text": ("…" if a else "") + text[a:a + 160] + ("…" if a + 160 < len(text) else "")})
        if len(out) >= limit:
            break
except sqlite3.Error:
    out = []
print(json.dumps(out))
"""
SEARCH_MAX = 50


def search(host, platform: str, q: str, keep_seconds: int = KEEP_SECONDS) -> list[dict]:
    """Kept group messages with every word of *q* in them, newest first, each
    with a snippet around the first word. *q* goes to the script on stdin."""
    if not q.split():
        return []
    body = json.dumps({"q": q, "keep": int(keep_seconds), "limit": SEARCH_MAX}).encode("utf-8")
    return _run_json(host, platform, _SEARCH_SCRIPT, stdin=body)


def messages_tag(host, platform: str, features: list[str], keep_hours: int = 24) -> str | None:
    """Changes whenever messages.db does, and every 10 minutes as rows age out
    of the 24 h window, so a poll that brings nothing new costs a stat, not a
    query and a megabyte of busy groups. Taken before the query, so a write
    racing it shows on the next poll."""
    # ponytail: real hosts only; a test fake has no file to stat, so it always re-reads.
    if not isinstance(host, LocalHost):
        return None
    try:
        st = os.stat(f"{paths.repo_path(platform, host.name)}/{MESSAGES_DB}")
    except OSError:
        return None
    return f"{st.st_mtime_ns}-{st.st_size}-{int(time.time() // 600)}-{keep_hours}-{','.join(sorted(features))}"
