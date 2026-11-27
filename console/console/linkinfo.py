"""What a group link leads to, before you join: name and member count.

Telegram: the automation looks a link up as its account without joining
(messages.checkChatInvite / contacts.resolveUsername) and writes the answer to
logs/link_previews.json, kept a day. A link it hasn't seen yet is queued as a
"preview" control request, which it picks up within ~2 s. (Telegram's public
t.me pages say the same, but stop answering a datacenter address after a few
lookups.)

Signal: a group can't be looked up without joining it. An invite to a group
you're already in is recognised by its fingerprint (sha256 of the link's key),
which the automation writes next to each group in logs/chats.json.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from urllib.parse import parse_qs, urlsplit

from . import paths, runner

TELEGRAM_HOSTS = {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}
# Telegram's own paths that aren't a group (as static/links.js lists them)
TELEGRAM_PAGES = {"share", "proxy", "socks", "iv", "s", "c", "setlanguage", "addstickers", "addemoji", "addtheme", "addlist"}
HASH = re.compile(r"\A[\w-]{1,64}\Z")
NAME = re.compile(r"\A[A-Za-z][\w]{3,31}\Z")
SIGNAL_INVITE = re.compile(r"\A(?:https|sgnl)://signal\.group/#([A-Za-z0-9_-]+)\Z")
PREVIEWS_FILE = "logs/link_previews.json"
LOOKUPS_FILE = "logs/lookups.json"   # find(): {query: {found, id, name, reason, at}}, both apps
# What find() takes, as the page normalises it: Telegram a username (no @,
# lower case) or a phone number; Signal a username (name.12). A Signal number
# needs no lookup: a chat opens on it directly.
FIND = {"telegram": re.compile(r"\A(?:[a-z]\w{3,31}|\+\d{7,15})\Z"),
        "signal": re.compile(r"\A[a-z_][a-z0-9_]{2,31}\.\d{2,9}\Z")}
KEEP = 24 * 3600
REASK = 30   # seconds before a link still unanswered is queued again
_asked: dict[tuple[str, str], float] = {}


def telegram_target(url: str) -> tuple[str, str] | None:
    """("invite", hash) or ("name", username) for a link that could be a
    Telegram group, else None. The automation reads links the same way
    (telegram-automation main.join_target)."""
    try:
        u = urlsplit(str(url or "").strip())
    except ValueError:
        return None
    if u.scheme == "tg":
        q = parse_qs(u.query)
        if u.netloc == "join" and HASH.match((q.get("invite") or [""])[0]):
            return ("invite", q["invite"][0])
        if u.netloc == "resolve" and NAME.match((q.get("domain") or [""])[0]):
            return ("name", q["domain"][0])
        return None
    try:
        if u.scheme not in ("http", "https") or (u.hostname or "") not in TELEGRAM_HOSTS or u.username or u.port:
            return None
    except ValueError:  # a port that isn't a number
        return None
    parts = u.path.split("/")[1:]
    if parts and parts[-1] == "":
        parts.pop()
    if len(parts) == 1 and parts[0].startswith("+") and HASH.match(parts[0][1:]):
        return ("invite", parts[0][1:])
    if len(parts) == 2 and parts[0] == "joinchat" and HASH.match(parts[1]):
        return ("invite", parts[1])
    if len(parts) == 1 and NAME.match(parts[0]) and parts[0].lower() not in TELEGRAM_PAGES \
            and not parts[0].lower().endswith("bot"):
        return ("name", parts[0])
    return None


def invite_key(url: str) -> str:
    """The fingerprint signal-automation writes for a group's invite link."""
    m = SIGNAL_INVITE.match(str(url or ""))
    return hashlib.sha256(m.group(1).encode()).hexdigest() if m else ""


def _answers(host, platform: str = "telegram", name: str = PREVIEWS_FILE) -> dict:
    """An automation's answers file, nothing older than a day."""
    try:
        data = json.loads(host.read(f"{paths.repo_path(platform, host.name)}/{name}").decode("utf-8"))
    except (OSError, ValueError):
        return {}
    cutoff = time.time() - KEEP
    return {k: v for k, v in data.items() if isinstance(v, dict) and v.get("at", 0) > cutoff} \
        if isinstance(data, dict) else {}


def preview(host, urls: list[str], features: dict[str, list[str]]) -> dict[str, dict]:
    """url -> {app, found, name, kind ("group" | "channel" | "person"), members,
    member (you're in it), approval, chat (Signal: your group's id)} or
    {app, pending: True} while the Telegram automation looks it up, or
    {app, found: False, reason} where it can't be told."""
    out, ask = {}, []
    signal_groups = telegram = None
    for url in urls:
        if SIGNAL_INVITE.match(url):
            if signal_groups is None:
                signal_groups = {c["invite"]: c for c in runner.chats(host, "signal")["chats"] if c.get("invite")}
            g = signal_groups.get(invite_key(url))
            out[url] = {"app": "signal", "found": True, "name": g["name"], "kind": "group", "members": g["members"],
                        "member": True, "chat": str(g["id"])} if g else {"app": "signal", "found": False, "reason": "signal"}
            continue
        target = telegram_target(url)
        if not target:
            out[url] = {"app": None, "found": False}
            continue
        if telegram is None:
            telegram = _answers(host)
        hit = telegram.get(f"{target[0]}:{target[1]}")
        if hit:
            out[url] = {"app": "telegram", **{k: v for k, v in hit.items() if k != "at"}}
        elif "link_preview" not in features.get("telegram", []):
            out[url] = {"app": "telegram", "found": False, "reason": "update"}
        else:
            out[url] = {"app": "telegram", "pending": True}
            if time.time() - _asked.get((host.name, url), 0) > REASK:
                ask.append(url)
    if ask:
        # ponytail: one in-memory map of what was asked when; it only stops repeats
        ask = ask[:20]   # the rest are asked on a later poll
        for url in ask:
            _asked[(host.name, url)] = time.time()
        if len(_asked) > 2000:
            _asked.clear()
        runner.request(host, "telegram", {"kind": "preview", "urls": ask}, features["telegram"])
    return out


def find(host, platform: str, query: str, features: list[str]) -> dict:
    """{found: True, id, name} for someone the automation found by username or
    number, {found: False, reason} if not, or {pending: True} while it looks
    (picked up within ~2 s). Raises ValueError / runner.NotSupported."""
    if not FIND[platform].match(query):
        raise ValueError("query")
    hit = _answers(host, platform, LOOKUPS_FILE).get(query)
    if hit:
        return {k: v for k, v in hit.items() if k != "at"}
    if time.time() - _asked.get((host.name, platform, query), 0) > REASK:
        runner.request(host, platform, {"kind": "find", "query": query}, features)
        _asked[(host.name, platform, query)] = time.time()
    return {"pending": True}
