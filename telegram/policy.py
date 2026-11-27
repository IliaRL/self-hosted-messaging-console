"""
policy.py — who gets which send, when, and at what pace.

Pure helpers over config dicts, shared by the scheduler and the one-shot
sends. KEEP THIS FILE IDENTICAL in signal-automation and telegram-automation;
the messaging console relies on both behaving the same.

Config keys read here (all optional — a config without them behaves exactly
as before):

    schedule[].targets          {"tags": [...], "ids": [...]}  — absent = everyone on
    schedule[].date             "YYYY-MM-DD" — a one-off send on that date only
    recipient.tags              ["family", ...]
    recipient.paused_until      "YYYY-MM-DD" — skipped through that date
    recipient.bypass_threshold  true — never skipped for low activity
    pacing                      {"min_seconds": 20, "max_seconds": 60}
    blackout_dates              ["2026-12-25", ...] — no scheduled sends at all

Message bodies never pass through this module and are never written by it.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import shutil
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

logger = logging.getLogger(__name__)

# Messages, the session and the logs are personal: everything this process
# creates is owner-only (every entry point imports this module).
os.umask(0o077)

RUNNER_VERSION = 2
FEATURES = [
    "targets", "variants", "one_off", "paused_until", "bypass_threshold",
    "pacing", "blackout_dates", "control", "history", "chats", "conversations", "chat_files",
    "chat_actions",  # react, edit, delete for everyone, reply with a quote
    "group_chats",   # group messages kept for Chats (read-only there)
    "group_join",    # join a group or channel from a link posted in a group, as this account
    "link_preview",  # name and size of a group link, looked up without joining
    "read_receipts", # delivered / read times on your direct messages
    "keep_hours",    # config.json "keep_hours": how long Chats messages are kept (message_store)
    "unread_check",  # an "unread" request fetches what Telegram still has unread
    "unread_keep",   # a direct message you haven't opened outlives keep_hours ("seen" requests)
    "multi_media",   # a slot's "image_paths": several photos/videos in one send (an album)
    "chat_albums",   # a console reply's "files": up to 10 photos/videos/files in one send
    "interval_start",  # interval slots follow the calendar from "start" (scheduler.interval_due)
    "find_people",   # a "find" request: someone to message, by username or number (logs/lookups.json)
]

CONTROL_DIR = Path("control")
HISTORY_FILE = Path("logs/sends.jsonl")
RUNNER_FILE = Path("logs/runner.json")
CHATS_FILE = Path("logs/chats.json")
_HISTORY_LOCK = threading.Lock()  # Signal appends from its reply thread too
HISTORY_KEEP_HOURS = 24  # send history older than this is deleted every loop tick

_CONTROL_NAME = re.compile(r"\A[a-z]+-[0-9]+\.json\Z")  # <kind>-<time_ns>.json
FILES_DIR = CONTROL_DIR / "files"   # console uploads for chat replies
_FILE_REF = re.compile(r"\A[0-9a-f]{32}/[^/\\]+\Z")  # <token>/<name>


def chat_file(ref) -> Path | None:
    """The upload a console reply names (control/files/<token>/<name>), or
    None if the reference is malformed or the file is gone."""
    if not isinstance(ref, str) or not _FILE_REF.match(ref) or ref.endswith(("/.", "/..")):
        return None
    path = FILES_DIR / ref
    return path if path.is_file() else None


CHAT_FILES_MAX = 10   # what one Signal message or Telegram album carries


def chat_files(req: dict) -> list[Path]:
    """The uploads a console reply names: its "files" (chat_albums) or its one
    "file", in order, skipping malformed references and files that are gone."""
    refs = req.get("files") if isinstance(req.get("files"), list) else [req.get("file")]
    return [p for p in (chat_file(r) for r in refs[:CHAT_FILES_MAX]) if p]


def drop_chat_file(path: Path) -> None:
    """Delete an upload (and its token folder) once it is sent or refused."""
    shutil.rmtree(path.parent, ignore_errors=True)


# ── Targeting ─────────────────────────────────────────────────────────────────

def media(slot: dict | None) -> list[str]:
    """A slot's photos and videos: "image_paths" when the console set several,
    else its one "image_path" (what every older config has)."""
    if not slot:
        return []
    return list(slot.get("image_paths") or []) or ([slot["image_path"]] if slot.get("image_path") else [])


def targeted(slot: dict, recipient: dict) -> bool:
    """True when *slot* is meant for *recipient* (ignores enabled)."""
    targets = slot.get("targets")
    if not targets:
        return True
    ids = {str(x) for x in targets.get("ids") or []}
    tags = set(targets.get("tags") or [])
    return str(recipient.get("id")) in ids or bool(tags & set(recipient.get("tags") or []))


def recipients_for(slot: dict, recipients: list[dict]) -> list[dict]:
    """Enabled recipients this slot sends to, in config order."""
    return [r for r in recipients if r.get("enabled", True) and targeted(slot, r)]


def fires_today(slot: dict, today: date) -> bool:
    """A slot with a "date" is a one-off; every other slot defers to its trigger."""
    one_off = slot.get("date")
    return not one_off or one_off == today.isoformat()


def blackout(cfg: dict, today: date) -> bool:
    return today.isoformat() in (cfg.get("blackout_dates") or [])


def paused(recipient: dict, today: date) -> bool:
    until = recipient.get("paused_until")
    return bool(until) and today.isoformat() <= str(until)


def bypasses_threshold(recipient: dict) -> bool:
    return bool(recipient.get("bypass_threshold"))


def pacing_delay(cfg: dict, rng: random.Random | None = None) -> float:
    """Seconds to wait between two recipients of one send. 0 = no pacing."""
    pacing = cfg.get("pacing") or {}
    try:
        lo = max(0.0, float(pacing.get("min_seconds", 0)))
        hi = max(lo, float(pacing.get("max_seconds", lo)))
    except (TypeError, ValueError):
        return 0.0
    if hi <= 0:
        return 0.0
    return (rng or random).uniform(lo, hi)


# ── Send history ──────────────────────────────────────────────────────────────

def record(slot: int | str | None, recipient: dict, outcome: str) -> None:
    """Append one outcome line. *outcome* is a short code such as "sent",
    "skipped:threshold" or "failed:Timeout" — never message text."""
    line = {
        "at": datetime.now().isoformat(timespec="seconds"),
        "slot": slot,
        "id": recipient.get("id"),
        "name": recipient.get("name") or "",
        "outcome": outcome,
    }
    try:
        HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        with _HISTORY_LOCK, HISTORY_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("Could not write send history: %s", exc)


def trim_history() -> None:
    """Keep only the last HISTORY_KEEP_HOURS of send history."""
    with _HISTORY_LOCK:
        _trim_history()


def _trim_history() -> None:
    try:
        lines = HISTORY_FILE.read_text(encoding="utf-8").splitlines(keepends=True)
    except FileNotFoundError:
        return
    cutoff = (datetime.now() - timedelta(hours=HISTORY_KEEP_HOURS)).isoformat(timespec="seconds")
    keep = []
    for line in lines:
        try:
            if json.loads(line)["at"] >= cutoff:  # ISO strings sort by time
                keep.append(line)
        except (ValueError, KeyError, TypeError):
            pass  # unreadable line: drop it
    if len(keep) != len(lines):
        HISTORY_FILE.write_text("".join(keep), encoding="utf-8")


# ── What this runner can do (read by the console) ─────────────────────────────

def write_runner_info(platform: str) -> None:
    info = {
        "platform": platform,
        "version": RUNNER_VERSION,
        "features": FEATURES,
        "pid": os.getpid(),
        "started_at": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        RUNNER_FILE.parent.mkdir(parents=True, exist_ok=True)
        RUNNER_FILE.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not write runner info: %s", exc)


def write_chats(chats: list[dict]) -> None:
    """Cache of chats/groups the account can reach: [{id, name, type}]."""
    try:
        CHATS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CHATS_FILE.with_suffix(".tmp")
        # post_known: groups carry "post" when they can't be posted in, so the
        # console can tell "can send" from an older list that didn't say.
        tmp.write_text(json.dumps({"updated_at": datetime.now().isoformat(timespec="seconds"), "post_known": True,
                                   "chats": chats}, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(CHATS_FILE)
    except OSError as exc:
        logger.warning("Could not write chat list: %s", exc)


# ── Control requests from the console ─────────────────────────────────────────

def take_control_requests(kinds: tuple[str, ...] | None = None) -> list[dict]:
    """Read and delete every pending request in control/ (only those of
    *kinds*, if given; the rest stay for later), oldest first.

    The console writes each request atomically (temp file + rename) as
    control/<kind>-<time_ns>.json. A malformed file is deleted and skipped so
    it can never wedge the loop.
    """
    if not CONTROL_DIR.is_dir():
        return []
    pending = [p for p in CONTROL_DIR.iterdir() if _CONTROL_NAME.match(p.name)
               and (kinds is None or p.name.split("-")[0] in kinds)]
    # Oldest first by the time_ns in the name, not alphabetically by kind.
    pending.sort(key=lambda p: int(p.name.split("-")[1].split(".")[0]))
    out = []
    for path in pending:
        # Claim it first: a rename only one taker can win, so a request picked
        # up by two threads at once still runs once.
        claimed = path.with_name(path.name + ".taken")
        try:
            path.rename(claimed)
        except OSError:
            continue
        try:
            req = json.loads(claimed.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            req = None
        try:
            claimed.unlink()
        except OSError:
            pass
        if isinstance(req, dict) and isinstance(req.get("kind"), str):
            out.append(req)
        else:
            logger.warning("Ignoring malformed control request %s.", path.name)
    return out


def request_recipients(req: dict, slot: dict | None, recipients: list[dict], today: date) -> list[dict]:
    """Recipients for a console "now"/"test" request.

    Explicit ids win (the operator picked them, so pauses don't apply).
    Without ids, a "now" goes to the slot's normal audience minus anyone
    paused; a "test" needs explicit ids.
    """
    ids = req.get("ids")
    if ids:
        wanted = {str(x) for x in ids}
        return [r for r in recipients if str(r.get("id")) in wanted]
    if req.get("kind") == "now" and slot is not None:
        return [r for r in recipients_for(slot, recipients) if not paused(r, today)]
    return []


def sleep_between(cfg: dict, first: bool) -> None:
    """Blocking pacing sleep for synchronous senders (Signal)."""
    if first:
        return
    delay = pacing_delay(cfg)
    if delay:
        time.sleep(delay)


# ── Health for the console's Service tab (logs/health.json) ──────────────────
# Counts only, never text: alerts sent per day (ntfy.sh allows ~250 a day per
# IP, shared by both automations on the VPS) and any fields set_health() adds.
HEALTH_FILE = Path("logs/health.json")


def _update_health(change) -> None:
    try:
        data = json.loads(HEALTH_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    change(data)
    try:
        HEALTH_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = HEALTH_FILE.with_suffix(f".{os.getpid()}.tmp")   # two processes may write it
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(HEALTH_FILE)
    except OSError as exc:
        logger.warning("Could not write health file: %s", type(exc).__name__)


def count_alert() -> None:
    """One more ntfy alert sent today; only today's and yesterday's are kept.
    ponytail: read-modify-write without a lock; two processes racing can lose a
    count, which only makes the daily number a little low."""
    today = date.today()
    keep = {today.isoformat(), (today - timedelta(days=1)).isoformat()}

    def change(data):
        alerts = {k: v for k, v in (data.get("alerts") or {}).items() if k in keep}
        alerts[today.isoformat()] = alerts.get(today.isoformat(), 0) + 1
        data["alerts"] = alerts
    _update_health(change)


def set_health(**fields) -> None:
    _update_health(lambda data: data.update(fields))


# ── ntfy.sh alerts ───────────────────────────────────────────────────────────
NTFY_RETRY_WAITS = (2, 6)   # seconds before the 2nd and 3rd try


def ntfy(title: str, body: str, tags: str, priority: str = "default") -> bool:
    """Push a content-free alert to ntfy.sh, trying up to three times when
    ntfy.sh is unreachable or busy (5xx/429). Callers pass fixed wording only:
    never a name, number, chat or message text, since ntfy.sh is a third
    party. With no NTFY_TOPIC set, nothing is sent (no default topic).
    Blocks for up to ~40 s, so async code runs it in an executor."""
    topic = os.getenv("NTFY_TOPIC", "").strip()
    if not topic:
        return False
    for wait in (0, *NTFY_RETRY_WAITS):
        time.sleep(wait)
        try:
            resp = requests.post(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"),
                                 headers={"Title": title, "Priority": priority, "Tags": tags}, timeout=10)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ntfy alert failed: %s", type(exc).__name__)
            continue
        if resp.ok:
            count_alert()
            return True
        logger.warning("ntfy returned %d.", resp.status_code)
        if resp.status_code < 500 and resp.status_code != 429:
            return False   # a bad topic or request; trying again won't help
    logger.error("ntfy alert not delivered after %d tries.", 1 + len(NTFY_RETRY_WAITS))
    return False


LOOKUPS_FILE = Path("logs/lookups.json")
LOOKUPS_KEEP = 24 * 3600


def _lookups() -> dict:
    try:
        data = json.loads(LOOKUPS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    cutoff = time.time() - LOOKUPS_KEEP
    return {k: v for k, v in data.items() if isinstance(v, dict) and v.get("at", 0) > cutoff} \
        if isinstance(data, dict) else {}


def save_lookup(query: str, answer: dict) -> None:
    """The console's "find" answer for *query* ({found, id, name}, or {found:
    False, reason}), kept a day in logs/lookups.json for the console to read."""
    data = _lookups()
    data[query] = {**answer, "at": time.time()}
    tmp = LOOKUPS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(LOOKUPS_FILE)


def found_name(chat) -> str:
    """The name a "find" gave *chat*, so a first message to someone new isn't
    nameless in Chats; else ''."""
    return next((v.get("name") or "" for v in _lookups().values() if v.get("found") and str(v.get("id")) == str(chat)), "")
