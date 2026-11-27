"""
main.py — Entry point for the Telegram automation scheduler.

This is the Telegram analogue of signal-automation's main.py, with one
deliberate architectural change: Signal ran TWO processes (scheduler +
WebSocket listener) sharing state over SQLite. Telethon sessions must not be
opened by two processes at once (the .session file is SQLite and concurrent
writers corrupt it), so here a SINGLE async process runs both:

  * the `schedule`-library job loop (scheduled sends), and
  * Telethon event handlers (incoming DM/secret → ntfy, group-message counting)

both cooperating on one asyncio event loop.

Usage
-----
    python main.py [--config config.json] [--send-test] [--send-now]

Flags
-----
--config PATH    Path to the JSON config file (default: config.json).
--send-test      Send a one-shot test message to every enabled recipient, exit.
--send-now       Send the real configured message+image to all enabled
                 recipients now, then exit.

Like the Signal project, main.py does NOT auto-load .env — it reads secrets
from the environment (docker-compose.yml passes them in from .env).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import logging.handlers
import re
import sys
import time
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import schedule
from telethon import errors, events, functions, utils
from telethon.tl.types import (
    Channel,
    Chat,
    ChatInvite,
    ChatInviteAlready,
    ChatInvitePeek,
    PeerUser,
    ReactionEmoji,
    UpdateEncryptedMessagesRead,
    UpdateMessageReactions,
    UpdateReadHistoryOutbox,
    User,
)

import activity_tracker
import message_store
import policy
from config_loader import load_config
from scheduler import register_jobs
from telegram_client import (
    DeletedTelegramAccount,
    SecretChatNotReady,
    TelegramSendError,
    TelegramSender,
)

try:
    from telethon_secret_chat import SECRET_TYPES
except Exception:  # noqa: BLE001
    SECRET_TYPES = None


# ──────────────────────────────────────────────────────────────────────────────
# Logging
# ──────────────────────────────────────────────────────────────────────────────

def setup_logging(log_cfg: dict) -> None:
    log_level = getattr(logging, log_cfg.get("level", "INFO").upper(), logging.INFO)
    log_file = log_cfg.get("log_file", "logs/telegram_automation.log")

    Path(log_file).parent.mkdir(parents=True, exist_ok=True)

    fmt = logging.Formatter(
        "%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(log_level)

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    root.addHandler(ch)

    # Rotate every 12 h and keep one old file, so no log line is older than
    # 24 h. (config logging.max_bytes / backup_count are no longer used.)
    fh = logging.handlers.TimedRotatingFileHandler(
        log_file, when="H", interval=12, backupCount=1, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)

    # Telethon is chatty at INFO; keep its noise down unless we're debugging.
    logging.getLogger("telethon").setLevel(max(log_level, logging.WARNING))


logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────────────────────────
# ntfy notifications (ported from signal-automation)
# ──────────────────────────────────────────────────────────────────────────────

def _ntfy(title: str, body: str, tags: str, priority: str = "default") -> bool:
    """Content-free alert to ntfy.sh, with retries (policy.ntfy). Never a
    name, username, chat or message text."""
    return policy.ntfy(title, body, tags, priority)


def run_alert(outcomes: list[str]) -> bool:
    """One alert per run, not per recipient: ntfy.sh allows 250 a day per IP,
    shared with the incoming-message alerts. Counts the run's outcomes as
    "Sent to X of Y chats"; a failure makes it high priority. A run where
    every chat was skipped sends nothing. Blocking: call it via an executor."""
    outcomes = [o for o in outcomes if o not in UNPOSTABLE]   # not part of the audience
    sent = sum(o in ("sent", "dry-run") for o in outcomes)
    failed = sum(o.startswith("failed") for o in outcomes)
    if not (sent or failed):
        return False
    body = f"Sent to {sent} of {len(outcomes)} chat{'s' if len(outcomes) != 1 else ''}."
    if failed:
        body += f" {failed} failed, details in the console."
        return _ntfy("Xbox", body, "rotating_light", "high")
    return _ntfy("Xbox", body, "outbox_tray,white_check_mark")


async def send_run_alert(outcomes: list[str]) -> None:
    await asyncio.get_running_loop().run_in_executor(None, run_alert, outcomes)


def _user_row(user) -> dict:
    """A person, as the console's contact picker lists them."""
    return {"id": utils.get_peer_id(user), "type": "dm",
            "name": utils.get_display_name(user) or (f"@{user.username}" if user.username else ""),
            "sub": f"@{user.username}" if user.username else ""}


def post_reason(entity) -> str:
    """Why this account can't post in a group or channel, or "" if it can."""
    if getattr(entity, "left", False) or getattr(entity, "deactivated", False):
        return "not-member"
    admin = getattr(entity, "admin_rights", None)
    if getattr(entity, "creator", False) or (admin and (not getattr(entity, "broadcast", False) or admin.post_messages)):
        return ""
    if getattr(entity, "broadcast", False):
        return "admins-only"
    if getattr(getattr(entity, "banned_rights", None), "send_messages", False):
        return "restricted"
    if getattr(getattr(entity, "default_banned_rights", None), "send_messages", False):
        return "admins-only"
    return ""


UNPOSTABLE = ("skipped:admins-only", "skipped:not-member", "skipped:restricted")


async def member_count(client, entity) -> int | None:
    """How many people are in a group. A dialog's supergroup often leaves its
    count out, so that one takes a request of its own (no admin rights needed)."""
    count = getattr(entity, "participants_count", None)
    if count is not None or not isinstance(entity, Channel):
        return count
    try:
        return (await client(functions.channels.GetFullChannelRequest(entity))).full_chat.participants_count
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not count a group's members: %s", type(exc).__name__)
        return None


_JOIN_HASH = re.compile(r"\A[\w-]{1,64}\Z")
_JOIN_NAME = re.compile(r"\A[A-Za-z]\w{3,31}\Z")


def join_target(url) -> tuple[str, str] | None:
    """("invite", hash) or ("name", username) from a t.me / tg:// group link,
    as the console's linkinfo.telegram_target reads it; anything else None."""
    try:
        u = urlsplit(str(url or "").strip())
    except ValueError:
        return None
    if u.scheme == "tg":
        q = parse_qs(u.query)
        key, kind = {"join": ("invite", "invite"), "resolve": ("domain", "name")}.get(u.netloc, (None, None))
        value = (q.get(key) or [""])[0] if key else ""
        ok = _JOIN_HASH if kind == "invite" else _JOIN_NAME
        return (kind, value) if kind and ok.match(value) else None
    if u.scheme not in ("http", "https") or u.hostname not in ("t.me", "www.t.me", "telegram.me", "www.telegram.me") \
            or u.username or u.port:
        return None
    parts = u.path.split("/")[1:]
    if parts and parts[-1] == "":
        parts.pop()
    if len(parts) == 1 and parts[0].startswith("+") and _JOIN_HASH.match(parts[0][1:]):
        return ("invite", parts[0][1:])
    if len(parts) == 2 and parts[0] == "joinchat" and _JOIN_HASH.match(parts[1]):
        return ("invite", parts[1])
    if len(parts) == 1 and _JOIN_NAME.match(parts[0]) and not parts[0].lower().endswith("bot"):
        return ("name", parts[0])
    return None


PREVIEWS_FILE = Path("logs/link_previews.json")
PREVIEWS_KEEP = 24 * 3600


def load_previews() -> dict:
    """{"invite:<hash>" | "name:<username>": {found, name, kind, members, member, at}},
    nothing older than a day."""
    try:
        data = json.loads(PREVIEWS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    cutoff = time.time() - PREVIEWS_KEEP
    return {k: v for k, v in data.items() if isinstance(v, dict) and v.get("at", 0) > cutoff} \
        if isinstance(data, dict) else {}


def save_previews(previews: dict) -> None:
    try:
        tmp = PREVIEWS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(previews, ensure_ascii=False), encoding="utf-8")
        tmp.replace(PREVIEWS_FILE)
    except OSError as exc:
        logger.warning("Could not write link previews: %s", type(exc).__name__)


def _display_name(entity, fallback) -> str:
    """"First Last (@username)", whichever parts exist, else *fallback*."""
    full_name = " ".join(p for p in [getattr(entity, "first_name", None),
                                     getattr(entity, "last_name", None)] if p)
    username = getattr(entity, "username", None)
    if username:
        return f"{full_name} (@{username})" if full_name else f"@{username}"
    return full_name or str(fallback)


def media_text(msg) -> str:
    """What the Chats tab shows for a message: its text, after a 📎 line with
    the file name (or "Photo") when it carries a file, and a 🔗 line for each
    link it hides, so you can see where those go."""
    f = getattr(msg, "file", None)
    label = f"📎 {f.name or ('Photo' if getattr(msg, 'photo', None) else 'File')}" if f else ""
    raw = getattr(msg, "raw_text", "") or ""
    hidden = [f"🔗 {u}" for u in dict.fromkeys(hidden_links(msg)) if u not in raw]
    return "\n".join([label, raw, *hidden]).strip() or "(no text)"


def hidden_links(msg) -> list[str]:
    """Links a message's text doesn't show: behind a word, or on a button."""
    urls = [getattr(e, "url", None) for e in getattr(msg, "entities", None) or []]
    for row in getattr(getattr(msg, "reply_markup", None), "rows", None) or []:
        urls += [getattr(b, "url", None) for b in row.buttons]
    return [u for u in urls if u]


async def keep_media(msg) -> str | None:
    """Save a message's photo/video/file for the Chats tab (24 h,
    message_store.keep_file) and return its reference, or None."""
    f = getattr(msg, "file", None)
    if not f or (f.size or 0) > message_store.MEDIA_MAX:
        return None
    try:
        data = await msg.download_media(bytes)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not fetch a file: %s", type(exc).__name__)
        return None
    return message_store.keep_file(f.name or f"photo{f.ext or '.jpg'}", data) if data else None


async def keep_group(event, direction: str) -> None:
    """Keep a group message for the Chats tab (24 h, like DMs). Never alerts.
    ponytail: your own (and scheduled) group sends keep only their 📎 label,
    not one download per group of a send to many groups."""
    try:
        title = getattr(await event.get_chat(), "title", "") or ""
    except Exception:  # noqa: BLE001
        title = ""
    sender = None
    if direction == "in":
        try:
            sender = _display_name(await event.get_sender(), event.sender_id)
        except Exception:  # noqa: BLE001
            sender = ""
    message_store.add(event.chat_id, "group", title, direction, media_text(event.message), mid=event.id,
                      quote=event.message.reply_to_msg_id, sender=sender,
                      sender_id=event.sender_id if direction == "in" and (event.sender_id or 0) > 0 else None,
                      file=await keep_media(event.message) if direction == "in" else None)


def reactions(r) -> tuple[str, str]:
    """(yours, theirs) from a private chat's MessageReactions: the emoji you
    chose, and any emoji counted beyond your own pick."""
    mine = theirs = ""
    for rc in getattr(r, "results", None) or []:
        emoji = getattr(rc.reaction, "emoticon", "") or ""
        chosen = rc.chosen_order is not None
        if chosen:
            mine = emoji
        if rc.count - chosen > 0:
            theirs = emoji
    return mine, theirs


def store_reactions(chat, mid, r) -> None:
    mine, theirs = reactions(r)
    message_store.react(chat, mid, mine, mine=True)
    message_store.react(chat, mid, theirs, mine=False)


def send_ntfy_incoming() -> bool:
    """Push "You got a message on Xbox" (Xbox = Telegram, so the alert never names it);
    you read it in the console's Chats tab. High priority: the iPhone ntfy app
    makes it time-sensitive, so Focus and the notification summary don't hold it."""
    return _ntfy("Xbox", "You got a message on Xbox", "video_game", "high")


def alert_incoming(what: str) -> None:
    """send_ntfy_incoming in the background: with its retries it can take
    ~40 s, and Telethon's updates must not wait. Called before the message is
    saved, so nothing in saving it can stop the alert."""
    def go():
        if send_ntfy_incoming():
            logger.info("New %s alert sent.", what)
    asyncio.get_running_loop().run_in_executor(None, go)


SWEEP_EVERY = 300      # seconds between checks for direct messages Telegram didn't push
SWEEP_PER_CHAT = 50    # unread messages fetched per chat, at most


def send_ntfy_test() -> bool:
    """Send a safe test notification directly to the configured ntfy topic."""
    return _ntfy("Xbox", "Test alert: notifications are working.", "video_game")


# ──────────────────────────────────────────────────────────────────────────────
# Automation
# ──────────────────────────────────────────────────────────────────────────────

TEST_MESSAGE = "🤖 Telegram automation test message — it works!"


class Automation:
    """Holds shared state and bridges the sync scheduler to async sends."""

    def __init__(self, cfg: dict, sender: TelegramSender, dry_run: bool = False) -> None:
        self.cfg = cfg
        self.sender = sender
        self.min_messages = cfg.get("min_messages_threshold", 0)
        self.dry_run = dry_run
        self.unpostable: dict[str, str] = {}   # group id -> why it can't be posted in (refresh_chats)

    # ── sync → async bridge used by the scheduler jobs ──────────────────────
    def make_fire_fn(self):
        def fire(index: int, slot: dict) -> None:
            # Runs inside the event loop (called from the schedule task), so
            # create_task is safe. One task per slot: its recipients go out one
            # after another (paced), never all at the same instant.
            asyncio.create_task(self.run_slot(index, slot))

        return fire

    async def _paced(self, first: bool) -> None:
        if not first:
            delay = policy.pacing_delay(self.cfg)
            if delay:
                await asyncio.sleep(delay)

    async def run_slot(self, index: int, slot: dict) -> None:
        today = date.today()
        if not policy.fires_today(slot, today):
            return
        audience = policy.recipients_for(slot, self.cfg.get("recipients", []))
        if policy.blackout(self.cfg, today):
            logger.info("Send time %d skipped: %s is a blackout date.", index + 1, today)
            for r in audience:
                policy.record(index, r, "skipped:blackout")
            return
        first, outcomes = True, []
        for r in audience:
            why = self.unpostable.get(str(r.get("id"))) if r.get("type") == "group" else None
            if policy.paused(r, today) or why:
                outcome = f"skipped:{why or 'paused'}"
                policy.record(index, r, outcome)
                outcomes.append(outcome)
                continue
            await self._paced(first)
            outcome = await self.deliver(r, slot["message"], policy.media(slot),
                                         bypass_threshold=policy.bypasses_threshold(r))
            policy.record(index, r, outcome)
            outcomes.append(outcome)
            if not outcome.startswith("skipped"):
                first = False
        await send_run_alert(outcomes)

    # ── Requests the console drops in control/ ──────────────────────────────
    async def handle_control(self) -> None:
        slots = self.cfg.get("schedule", [])
        recipients = self.cfg.get("recipients", [])
        for req in policy.take_control_requests():
            kind = req["kind"]
            try:
                if kind == "reply":
                    await self._reply(req)
                    continue
                if kind == "secret":
                    await self._start_secret(req)
                    continue
                if kind in ("react", "edit", "delete"):
                    await self._message_action(req)
                    continue
                if kind == "join":
                    await self._join(req)
                    continue
                if kind == "preview":
                    await self._preview(req)
                    continue
                if kind == "seen":   # opened in the console: may go at keep_hours now
                    message_store.seen(req.get("marks") if isinstance(req.get("marks"), dict) else {})
                    continue
                if kind == "unread":   # the console's "Check Telegram"
                    asyncio.create_task(self.check_unread())
                    continue
                if kind == "now":
                    index = req.get("slot")
                    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(slots):
                        logger.warning("Console send-now names no valid send time — ignored.")
                        continue
                    slot, label = slots[index], index
                    message, files = slot["message"], policy.media(slot)
                elif kind == "test":
                    slot, label, message, files = None, "test", TEST_MESSAGE, []
                else:
                    logger.warning("Unsupported console request '%s' — ignored.", kind)
                    continue
                targets = policy.request_recipients(req, slot, recipients, date.today())
                logger.info("Console %s request: %d recipient(s).", kind, len(targets))
                # In the background, like a scheduled slot: a paced send takes
                # minutes, and chat replies must not wait for it.
                asyncio.create_task(self._send_to(kind, label, targets, message, files))
            except Exception as exc:  # noqa: BLE001
                logger.error("Console %s request failed: %s", kind, type(exc).__name__)

    async def _send_to(self, kind: str, label, targets: list[dict], message: str, files) -> None:
        outcomes = []
        try:
            first = True
            for r in targets:
                why = self.unpostable.get(str(r.get("id"))) if r.get("type") == "group" else None
                if why:   # can't post there: say so, as a scheduled run does, instead of an error
                    outcomes.append(f"skipped:{why}")
                    policy.record(label, r, outcomes[-1])
                    continue
                await self._paced(first)
                first = False
                # Manual sends always go out regardless of activity.
                outcomes.append(await self.deliver(r, message, files, bypass_threshold=True))
                policy.record(label, r, outcomes[-1])
            await send_run_alert(outcomes)
        except Exception as exc:  # noqa: BLE001
            logger.error("Console %s request failed: %s", kind, type(exc).__name__)

    async def _reply(self, req: dict) -> None:
        """Send a typed reply, a file, or both, to one chat. The text came from
        the console via a control file that is already deleted; it is never
        logged. An uploaded file is deleted as soon as it is sent or refused."""
        to, text = req.get("to"), req.get("text") or ""
        paths, name, known = policy.chat_files(req), "", None
        # One row per file, the text with the first, as the album's messages
        # arrive (and as the thread draws them).
        stored = lambda i, p: f"📎 {p.name}\n{text if i == 0 else ''}".strip()  # noqa: E731
        try:
            if not to or not isinstance(text, str) or not (text.strip() or paths):
                logger.warning("Console reply missing a recipient, text or file — ignored.")
                return
            known = next((r for r in self.cfg.get("recipients", []) if str(r.get("id")) == str(to)), None)
            name = (known or {}).get("name") or message_store.name_of(to) or policy.found_name(to)
            if req.get("type") == "secret" or (known and (known.get("type") or "").lower() == "secret"):
                await self.sender.send(known or {"type": "secret", "id": to, "name": name}, text,
                                       [str(p) for p in paths] or None)
                for i, p in enumerate(paths):
                    message_store.add(to, "secret", name, "out", stored(i, p), file=message_store.keep_file(p.name, src=p))
                if not paths:
                    message_store.add(to, "secret", name, "out", text)
            else:
                # Only a message still in the store can be quoted (it has to exist to tap it).
                quote = int(req["quote"]) if req.get("quote") and message_store.get(to, req["quote"]) else None
                if paths:
                    # A console recording (converted to Ogg Opus) goes as a voice note, with the waveform.
                    voice = len(paths) == 1 and req.get("voice") is True and paths[0].suffix.lower() == ".ogg"
                    # Several go as one album, the text as its caption.
                    sent = await self.sender.client.send_file(
                        int(to), [str(p) for p in paths] if len(paths) > 1 else str(paths[0]),
                        caption=text or None, reply_to=quote, voice_note=voice)
                    sent = sent if isinstance(sent, list) else [sent]
                    # Same mids as the outgoing-message events, so echoes aren't stored twice.
                    for i, p in enumerate(paths):
                        message_store.add(to, "dm", name, "out", stored(i, p),
                                          mid=getattr(sent[i] if i < len(sent) else None, "id", None),
                                          quote=quote if i == 0 else None, file=message_store.keep_file(p.name, src=p))
                else:
                    sent = await self.sender.client.send_message(int(to), text, reply_to=quote)
                    message_store.add(to, "dm", name, "out", text, mid=getattr(sent, "id", None), quote=quote)
            logger.info("Console reply sent%s.", f" with {len(paths)} file(s)" if paths else "")
            policy.record("reply", known or {"id": to, "name": name}, "sent")
        except Exception as exc:  # noqa: BLE001
            # Shown in the thread, so a failed reply never just vanishes.
            # ponytail: a note, not the reply itself; type it again to retry.
            message_store.add(to, "dm", name, "note", f"Your reply didn't go through ({type(exc).__name__}). Send it again.")
            policy.record("reply", known or {"id": to, "name": name}, f"failed:{type(exc).__name__}")
            logger.error("Console reply failed: %s", type(exc).__name__)
        finally:
            for p in paths:
                policy.drop_chat_file(p)

    async def _message_action(self, req: dict) -> None:
        """React to, edit, or delete for both sides one message in a direct
        (not secret) chat. Telegram lets either side delete any message in a
        private chat; only your own can be edited."""
        kind, to = req["kind"], req.get("to")
        row = message_store.get(to, req.get("mid")) if to else None
        if row is None or row["type"] != "dm" or row["dir"] not in ("in", "out"):
            logger.warning("Console %s request names no message from the last 24 h — ignored.", kind)
            return
        client, chat, mid = self.sender.client, int(to), int(row["mid"])
        if kind == "react":
            emoji = req.get("emoji") or ""
            await client(functions.messages.SendReactionRequest(
                peer=chat, msg_id=mid, reaction=[ReactionEmoji(emoticon=emoji)] if emoji else []))
            message_store.react(to, mid, emoji, mine=True)
        elif kind == "edit":
            text = req.get("text") or ""
            if row["dir"] != "out" or not isinstance(text, str) or not text.strip():
                logger.warning("Console edit names someone else's message, or has no text — ignored.")
                return
            await client.edit_message(chat, mid, text)
            message_store.edit(to, mid, text)
        else:
            await client.delete_messages(chat, [mid], revoke=True)
            message_store.remove(to, mid, placeholder=False)
        logger.info("Console %s request done.", kind)

    async def _join(self, req: dict) -> None:
        """Join a group or channel from a link posted in group *to*, as this
        account, and say how it went in that thread. The link is never logged."""
        to, target = str(req.get("to") or ""), join_target(req.get("url"))
        if not to or not target:
            logger.warning("Console join request has no valid group link — ignored.")
            return
        kind, value = target
        try:
            if kind == "invite":
                await self.sender.client(functions.messages.ImportChatInviteRequest(value))
            else:
                await self.sender.client(functions.channels.JoinChannelRequest(value))
            note = "Joined that group. It's in your Groups list."
            await self.refresh_chats()  # or it wouldn't show for up to an hour
        except errors.UserAlreadyParticipantError:
            note = "You're already in that group."
        except errors.InviteRequestSentError:
            note = "Asked to join that group. An admin has to approve you."
        except (errors.InviteHashExpiredError, errors.InviteHashInvalidError,
                errors.UsernameNotOccupiedError, errors.UsernameInvalidError, errors.ChannelPrivateError):
            note = "Couldn't join that group. The link has expired or was reset."
        except Exception as exc:  # noqa: BLE001
            logger.error("Console join request failed: %s", type(exc).__name__)
            note = "Couldn't join that group."
        else:
            logger.info("Console join request done.")
        message_store.add(to, "group", message_store.name_of(to), "note", note)

    async def _preview(self, req: dict) -> None:
        """What each group link leads to, looked up as this account without
        joining: name, group or channel, members, and whether you're in it.
        Answers go to logs/link_previews.json for the console. Links are never logged."""
        previews = load_previews()
        for url in (req.get("urls") or [])[:20]:
            target = join_target(url)
            if not target:
                continue
            kind, value = target
            try:
                info = await (self._invite_info(value) if kind == "invite" else self._name_info(value))
            except errors.FloodWaitError:
                logger.warning("Link lookups paused: Telegram asked to wait.")
                break
            except (errors.InviteHashExpiredError, errors.InviteHashInvalidError,
                    errors.UsernameNotOccupiedError, errors.UsernameInvalidError):
                info = {"found": False}
            except Exception as exc:  # noqa: BLE001
                logger.warning("Link lookup failed: %s", type(exc).__name__)
                continue
            previews[f"{kind}:{value}"] = {**info, "at": time.time()}
        save_previews(previews)

    async def _invite_info(self, invite: str) -> dict:
        r = await self.sender.client(functions.messages.CheckChatInviteRequest(invite))
        if isinstance(r, (ChatInviteAlready, ChatInvitePeek)):
            return await self._entity_info(r.chat, member=isinstance(r, ChatInviteAlready))
        if not isinstance(r, ChatInvite):
            return {"found": False}
        return {"found": True, "name": r.title or "", "kind": "channel" if r.broadcast else "group",
                "members": r.participants_count, "member": False, "approval": bool(r.request_needed)}

    async def _name_info(self, name: str) -> dict:
        r = await self.sender.client(functions.contacts.ResolveUsernameRequest(name))
        if r.chats:
            return await self._entity_info(r.chats[0], member=not getattr(r.chats[0], "left", True))
        return {"found": True, "name": utils.get_display_name(r.users[0]) if r.users else "", "kind": "person"}

    async def _entity_info(self, entity, member: bool) -> dict:
        return {"found": True, "name": getattr(entity, "title", "") or "",
                "kind": "channel" if getattr(entity, "broadcast", False) else "group",
                "members": await member_count(self.sender.client, entity), "member": member}

    async def preview_loop(self) -> None:
        """Link lookups the console is waiting on, every 2 s rather than the
        15 s of the main loop, so the Links sheet fills in quickly."""
        while True:
            for req in policy.take_control_requests(("preview", "find")):
                try:
                    await (self._find(req) if req["kind"] == "find" else self._preview(req))
                except Exception as exc:  # noqa: BLE001
                    logger.error("Console preview request failed: %s", type(exc).__name__)
            await asyncio.sleep(2)

    async def _find(self, req: dict) -> None:
        """Someone to start a chat with, by username or phone number, looked up
        as this account without messaging them (and so cached in the session,
        which a send by id needs). The answer goes to logs/lookups.json for the
        console; the query is never logged."""
        q = str(req.get("query") or "")
        try:
            r = await self.sender.client(functions.contacts.ResolvePhoneRequest(q[1:]) if q.startswith("+")
                                         else functions.contacts.ResolveUsernameRequest(q))
        except (errors.UsernameNotOccupiedError, errors.UsernameInvalidError,
                errors.PhoneNotOccupiedError, errors.PhoneNumberInvalidError):
            answer = {"found": False, "reason": "none"}
        except errors.FloodWaitError:
            logger.warning("Lookup paused: Telegram asked to wait.")
            return   # nothing saved: the console says no answer, try again later
        else:
            user = next((u for u in r.users if isinstance(r.peer, PeerUser) and u.id == r.peer.user_id), None)
            answer = {"found": True, "id": user.id, "name": _display_name(user, q)} if user \
                else {"found": False, "reason": "not-person"}
        policy.save_lookup(q, answer)
        logger.info("Console lookup done.")

    async def _start_secret(self, req: dict) -> None:
        """Ask a Telegram user (by id) for an end-to-end secret chat. It works
        once they accept; secret chats they start are auto-accepted."""
        to = req.get("to")
        if not to or self.sender.secret_manager is None:
            logger.warning("Console secret-chat request has no user, or secret chats are unavailable — ignored.")
            return
        user = await self.sender.client.get_entity(int(to))
        chat_id = await self.sender.secret_manager.start_secret_chat(user)
        name = _display_name(user, to)
        message_store.add(chat_id, "secret", name, "note",
                          "Secret chat requested. It works once they accept it in Telegram.")
        logger.info("Secret chat requested.")

    async def _on_new_secret(self, chat, created_by_me: bool) -> None:
        """Someone started a secret chat with you (auto-accepted): open it in
        the console's Chats and alert, before they've sent anything."""
        if created_by_me:
            return
        alert_incoming("secret-chat")
        try:
            try:
                who = _display_name(await self.sender.client.get_entity(chat.admin_id), chat.id)
            except Exception:  # noqa: BLE001
                who = "Secret chat"
            message_store.add(chat.id, "secret", who, "note", "Started a secret chat with you.")
        except Exception as exc:  # noqa: BLE001
            logger.error("Error in new-secret-chat handler: %s", type(exc).__name__)

    async def sweep(self, since: float | None = None) -> int:
        """Keep the direct messages Telegram still has unread that Chats
        doesn't have: ones that came while this was restarting, or that
        Telegram never pushed. With *since*, only newer ones (the periodic
        check); without, all of them (the console's "Check Telegram"). One you
        opened in the console stays found (message_store.seen_mid), since
        opening it there doesn't mark it read on Telegram. Returns how many."""
        client, found = self.sender.client, 0
        async for dialog in client.iter_dialogs():
            if since and not dialog.pinned and dialog.date and dialog.date.timestamp() < since:
                break   # newest first, pinned aside: the rest are older
            entity = dialog.entity
            if (not dialog.unread_count or not isinstance(entity, User) or entity.bot or entity.is_self
                    or getattr(entity, "deleted", False)):
                continue
            chat = utils.get_peer_id(entity)
            after = max(getattr(dialog.dialog, "read_inbox_max_id", 0) or 0, message_store.seen_mid(chat))
            who = _display_name(entity, chat)
            async for msg in client.iter_messages(entity, min_id=after, limit=SWEEP_PER_CHAT):
                at = msg.date.timestamp()
                # the last minute's may still be on their way through the listener
                if msg.out or getattr(msg, "action", None) or (since and not since <= at < time.time() - 60) \
                        or message_store.get(chat, msg.id):
                    continue
                if message_store.add(chat, "dm", who, "in", media_text(msg), mid=msg.id, quote=msg.reply_to_msg_id,
                                     file=await keep_media(msg), ts=at):
                    found += 1
                    activity_tracker.record_dm_sender(chat, who)
        return found

    async def sweep_loop(self) -> None:
        """Every SWEEP_EVERY, and right after a start: any direct message from
        the last keep_hours that Telegram didn't push gets saved and alerted."""
        while True:
            try:
                n = await self.sweep(since=time.time() - message_store.KEEP_SECONDS)
                if n:
                    logger.warning("Found %d direct message(s) Telegram didn't push; saved and alerted.", n)
                    alert_incoming("missed-message")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Unread check failed: %s", type(exc).__name__)
            await asyncio.sleep(SWEEP_EVERY)

    async def check_unread(self) -> None:
        """Every direct message Telegram has unread, into Chats (no alert:
        you asked). The console shows when and how many from health.json."""
        try:
            n = await self.sweep()
            logger.info("Unread check from the console: %d message(s) added.", n)
            policy.set_health(unread_check={"at": time.time(), "found": n})
        except Exception as exc:  # noqa: BLE001
            logger.warning("Unread check failed: %s", type(exc).__name__)
            policy.set_health(unread_check={"at": time.time(), "failed": type(exc).__name__})

    async def refresh_chats(self) -> None:
        """Load every dialog: fills Telethon's entity cache (needed to send to a
        DM by numeric id) and writes the chat list for the console's picker."""
        chats = []
        try:
            async for dialog in self.sender.client.iter_dialogs():
                entity = dialog.entity
                if isinstance(entity, User):
                    if entity.bot or getattr(entity, "deleted", False):
                        continue
                    chats.append(_user_row(entity))
                    # Anything read while this wasn't running. ponytail: Telegram
                    # doesn't say when, so those show the time we found out.
                    message_store.read_through(utils.get_peer_id(entity), time.time(),
                                               mid=getattr(dialog.dialog, "read_outbox_max_id", 0))
                elif isinstance(entity, (Chat, Channel)):
                    why = post_reason(entity)
                    chats.append({"id": utils.get_peer_id(entity), "name": getattr(entity, "title", "") or "",
                                  "type": "group", **({"post": why} if why else {}),
                                  # a channel: Chats lists groups only
                                  **({"broadcast": True} if getattr(entity, "broadcast", False)
                                     else {"members": await member_count(self.sender.client, entity)})})
            # Saved contacts you've never chatted with aren't dialogs; add them.
            seen = {c["id"] for c in chats}
            result = await self.sender.client(functions.contacts.GetContactsRequest(hash=0))
            chats += [_user_row(u) for u in getattr(result, "users", [])
                      if not u.bot and not getattr(u, "deleted", False) and utils.get_peer_id(u) not in seen]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not list chats for the console: %s", type(exc).__name__)
            return
        self.unpostable = {str(c["id"]): c["post"] for c in chats if c.get("post")}
        policy.write_chats(chats)
        policy.set_health(secret_chats=self.sender.secret_chat_count())

    async def deliver(
        self,
        recipient: dict,
        message: str,
        files: list[str] | str | None,
        bypass_threshold: bool = False,
    ) -> str:
        """Deliver to one recipient and return an outcome code for the send
        history: "sent", "dry-run", "skipped:threshold" or "failed:<kind>"."""
        files = [files] if isinstance(files, str) else list(files or [])
        rtype = (recipient.get("type") or "group").lower()

        # ── Activity-threshold gate: GROUPS ONLY ───────────────────────────
        # DMs and secret chats are never gated (project requirement: personal
        # messages always send).
        if rtype == "group" and self.min_messages > 0 and not bypass_threshold:
            count = activity_tracker.count_since_last_send(recipient["id"])
            if count < self.min_messages:
                logger.info(
                    "Skipping a group — only %d message(s) since last send "
                    "(threshold: %d).",
                    count, self.min_messages,
                )
                return "skipped:threshold"

        try:
            # Validate that every attachment actually exists even in dry run
            for f in files:
                if not Path(f).is_file():
                    raise FileNotFoundError(f"Image not found: {Path(f).resolve()}")

            if self.dry_run:
                logger.info("[DRY-RUN] Would deliver a scheduled message (%s).", rtype)
            else:
                await self.sender.send(recipient, message, files)
                logger.info("Delivered a scheduled message (%s).", rtype)

            if rtype == "group":
                activity_tracker.record_send(recipient["id"])
            return "dry-run" if self.dry_run else "sent"
        except DeletedTelegramAccount:
            logger.warning("A recipient's account is deleted; skipping it permanently.")
            return "failed:deleted-account"
        except SecretChatNotReady:
            logger.warning("A secret chat isn't accepted yet; skipped this time.")
            return "failed:secret-not-ready"
        except FileNotFoundError:
            logger.error("Image attachment missing.")
            return "failed:image"
        except TelegramSendError as exc:
            logger.error("Failed to send message: %s", type(exc.__cause__ or exc).__name__)
            return "failed:send"
        except Exception as exc:  # noqa: BLE001
            logger.error("Unexpected error while sending: %s", type(exc).__name__)
            return f"failed:{type(exc).__name__}"

    # ── Incoming-message listener (in-process, replaces receive_monitor) ────
    def register_listeners(self) -> None:
        client = self.sender.client
        assert client is not None

        @client.on(events.NewMessage(incoming=True))
        async def _on_message(event):  # noqa: ANN001
            try:
                if event.is_group or event.is_channel:
                    # Silent: count toward the activity threshold, and keep
                    # group messages (not broadcast channels) for Chats.
                    activity_tracker.record_group_message(event.chat_id)
                    if event.is_group:
                        await keep_group(event, "in")
                    return
                if event.is_private:
                    # Forward DMs to ntfy (mirrors Signal's DM → ntfy).
                    alert_incoming("message")
                    try:
                        who = _display_name(await event.get_sender(), event.chat_id)
                    except Exception:  # noqa: BLE001
                        who = str(event.chat_id)
                    activity_tracker.record_dm_sender(event.chat_id, who)
                    text = media_text(event.message)
                    # Kept 24 h for the console's Chats tab (message_store).
                    message_store.add(event.chat_id, "dm", who, "in", text, mid=event.id,
                                      quote=event.message.reply_to_msg_id, file=await keep_media(event.message))
            except Exception as exc:  # noqa: BLE001
                logger.error("Error in message listener: %s", type(exc).__name__)

        # DMs you send from your phone, so a thread in the console is complete.
        # Telethon also raises this for the automation's own sends, so only
        # chats that are already live in the store get them; otherwise every
        # scheduled DM broadcast would open a chat per recipient.
        # ponytail: a message you send from your phone to someone new shows
        # once they reply; tag automated sends by id if that matters.
        @client.on(events.NewMessage(outgoing=True))
        async def _on_sent(event):  # noqa: ANN001
            try:
                if event.is_group:
                    await keep_group(event, "out")
                    return
                if not event.is_private or not message_store.known(event.chat_id):
                    return
                try:
                    who = _display_name(await event.get_chat(), event.chat_id)
                except Exception:  # noqa: BLE001
                    who = ""
                # A console send echoes back here with the same mid; skip the
                # download when that row (and its file) is already stored.
                if message_store.get(event.chat_id, event.id):
                    return
                message_store.add(event.chat_id, "dm", who, "out", media_text(event.message), mid=event.id,
                                  quote=event.message.reply_to_msg_id, file=await keep_media(event.message))
            except Exception as exc:  # noqa: BLE001
                logger.error("Error in sent-message listener: %s", type(exc).__name__)

        # Edits and reactions in a direct or group chat, from anyone, on messages
        # already kept for the console. A reaction change can come as an edit
        # or as its own update, depending on the chat.
        @client.on(events.MessageEdited())
        async def _on_edit(event):  # noqa: ANN001
            try:
                row = message_store.get(event.chat_id, event.id) if event.is_private or event.is_group else None
                if row is None:
                    return
                text = media_text(event.message)
                if text != row["text"]:
                    message_store.edit(event.chat_id, event.id, text)
                store_reactions(event.chat_id, event.id, event.message.reactions)
            except Exception as exc:  # noqa: BLE001
                logger.error("Error in edit listener: %s", type(exc).__name__)

        @client.on(events.Raw(UpdateMessageReactions))
        async def _on_reactions(update):  # noqa: ANN001
            # Only messages already kept change, so a channel's do nothing.
            store_reactions(utils.get_peer_id(update.peer), update.msg_id, update.reactions)

        # They read your messages. Telegram sends no per-message receipt or read
        # time, only "everything up to here", so the time is when this arrives.
        @client.on(events.Raw(UpdateReadHistoryOutbox))
        async def _on_read(update):  # noqa: ANN001
            message_store.read_through(utils.get_peer_id(update.peer), time.time(), mid=update.max_id)

        @client.on(events.Raw(UpdateEncryptedMessagesRead))
        async def _on_secret_read(update):  # noqa: ANN001
            message_store.read_through(update.chat_id, update.date.timestamp(), ts=update.max_date.timestamp())

        # Added to (or removed from) a group: refresh the console's group list
        # now rather than at the hourly refresh. Other people joining don't count.
        @client.on(events.ChatAction())
        async def _on_chat_action(event):  # noqa: ANN001
            if not (event.created or event.user_added or event.user_joined or event.user_kicked or event.user_left):
                return
            me = await client.get_me(input_peer=True)   # cached by Telethon after the first call
            if event.created or me.user_id in (event.user_ids or []):
                await self.refresh_chats()

        # Deleted for everyone. Telegram doesn't say which private chat or
        # small group, but those message ids are unique across them; a
        # supergroup's deletion names it.
        @client.on(events.MessageDeleted())
        async def _on_deleted(event):  # noqa: ANN001
            for mid in event.deleted_ids:
                message_store.remove(event.chat_id, mid)

        # Incoming secret (E2E) messages → ntfy, if the extension is present.
        if SECRET_TYPES is not None and self.sender.secret_manager is not None:
            async def _on_secret(event):  # noqa: ANN001
                alert_incoming("secret-message")
                try:
                    text = getattr(event.decrypted_event, "message", None) or "(secret media)"
                    # The secret chat's own id, not the person's — the library
                    # leaves event.chat_id unset.
                    chat_id = getattr(getattr(event, "message", None), "chat_id", None)
                    who = "Secret chat"
                    if chat_id:
                        try:
                            # 1. Config recipients, 2. this chat's earlier messages,
                            # 3. the person the secret chat belongs to.
                            known = next((r for r in self.cfg.get("recipients", [])
                                          if str(r.get("id")) == str(chat_id)), None)
                            who = (known or {}).get("name") or message_store.name_of(chat_id)
                            if not who:
                                user_id = self.sender.secret_manager.get_secret_chat(chat_id).user_id
                                who = _display_name(await client.get_entity(user_id), chat_id)
                        except Exception:
                            who = who or "Secret chat"
                        message_store.add(chat_id, "secret", who, "in", text,
                                          mid=getattr(event.decrypted_event, "random_id", None))
                except Exception as exc:  # noqa: BLE001
                    logger.error("Error in secret listener: %s", type(exc).__name__)

            self.sender.secret_manager.add_secret_event_handler(
                event_type=SECRET_TYPES.decrypt, func=_on_secret
            )
            # The library calls this after auto-accepting a new secret chat.
            self.sender.secret_manager.new_chat_created = self._on_new_secret

    async def schedule_loop(self) -> None:
        """Run pending scheduled jobs every 15 s (mirrors Signal's loop)."""
        lists_at = asyncio.get_running_loop().time()
        while True:
            schedule.run_pending()
            if asyncio.get_running_loop().time() - lists_at > 3600:  # new contacts within the hour
                await self.refresh_chats()
                lists_at = asyncio.get_running_loop().time()
            await self.handle_control()
            message_store.purge()
            if PREVIEWS_FILE.exists():  # a group's name is kept a day at most, like its messages
                save_previews(load_previews())
            activity_tracker.purge()
            policy.trim_history()
            await asyncio.sleep(15)


# ──────────────────────────────────────────────────────────────────────────────
# Config / client construction
# ──────────────────────────────────────────────────────────────────────────────

def build_sender(cfg: dict) -> TelegramSender:
    acct = cfg.get("account", {})
    api_id_raw = acct.get("api_id", "")
    api_hash = acct.get("api_hash", "")

    if not api_id_raw or not api_hash:
        logger.error(
            "TELEGRAM_API_ID / TELEGRAM_API_HASH are not set. Get them from "
            "https://my.telegram.org and put them in .env."
        )
        sys.exit(1)
    try:
        api_id = int(api_id_raw)
    except (TypeError, ValueError):
        logger.error("TELEGRAM_API_ID must be an integer, got %r.", api_id_raw)
        sys.exit(1)

    session = acct.get("session") or "logs/telegram.session"
    secret_cfg = cfg.get("secret", {})
    secret_db = secret_cfg.get("db_path", "logs/secret_chats.db")
    Path(session).parent.mkdir(parents=True, exist_ok=True)
    Path(secret_db).parent.mkdir(parents=True, exist_ok=True)

    return TelegramSender(
        api_id=api_id,
        api_hash=api_hash,
        session_path=session,
        secret_db_path=secret_db,
        auto_accept_secret=secret_cfg.get("auto_accept", True),
        secret_ttl=secret_cfg.get("ttl_seconds", 86400),
    )


def enabled_recipients(cfg: dict) -> list[dict]:
    return [r for r in cfg.get("recipients", []) if r.get("enabled", True)]


# ──────────────────────────────────────────────────────────────────────────────
# One-shot modes
# ──────────────────────────────────────────────────────────────────────────────

async def run_oneshot(automation: Automation, cfg: dict, test: bool) -> None:
    recips = enabled_recipients(cfg)
    if not recips:
        logger.warning("No enabled recipients found in config.")
        return

    if test:
        message = TEST_MESSAGE
        files = []
    else:
        slots = [s for s in cfg.get("schedule", []) if s.get("enabled", True)]
        if not slots:
            logger.error("No enabled schedule slots found in config.")
            return
        message = slots[0]["message"]
        files = policy.media(slots[0])

    outcomes = []
    for r in recips:
        logger.info("%s → '%s' (%s).", "TEST" if test else "SEND-NOW",
                    r.get("name"), r.get("type"))
        # bypass_threshold=True — manual sends always go out (mirrors Signal).
        outcomes.append(await automation.deliver(r, message, files, bypass_threshold=True))
    await send_run_alert(outcomes)


# ──────────────────────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────────────────────

def validate_schedule(cfg: dict) -> int:
    """Register configured jobs with a no-op sender and return the job count."""
    schedule.clear()
    return register_jobs(cfg.get("schedule", []), lambda *_args: None)


async def async_main(args: argparse.Namespace) -> None:
    try:
        cfg = load_config(args.config)
        message_store.set_keep_hours(cfg.get("keep_hours", 24))
    except (FileNotFoundError, ValueError) as exc:
        print(f"[FATAL] Could not load config: {exc}", file=sys.stderr)
        sys.exit(1)

    setup_logging(cfg.get("logging", {}))
    logger.info("Telegram automation starting up.")
    if args.dry_run:
        logger.info("DRY RUN mode active: actual message delivery to Telegram will be bypassed.")

    if args.test_ntfy:
        if send_ntfy_test():
            logger.info("ntfy test notification sent successfully.")
            return
        logger.error("ntfy test notification failed.")
        sys.exit(1)

    if args.validate_schedule:
        n_jobs = validate_schedule(cfg)
        logger.info("Schedule validation registered %d job(s).", n_jobs)
        if n_jobs <= 0:
            sys.exit(1)
        return

    activity_tracker.init_db()

    sender = build_sender(cfg)
    await sender.start()  # connects (retries on network down), requires authorized session

    automation = Automation(cfg, sender, dry_run=args.dry_run)

    # ── One-shot modes ──────────────────────────────────────────────────────
    if args.send_test or args.send_now:
        await run_oneshot(automation, cfg, test=args.send_test)
        await sender.stop()
        logger.info("%s complete. Exiting.", "Test" if args.send_test else "Send-now")
        return

    # ── Long-running scheduler + listener ────────────────────────────────────
    recips = enabled_recipients(cfg)
    if not recips:
        # A fresh install has none yet: keep running so the chat list reaches
        # the console, where you pick who gets the message.
        logger.warning("No enabled recipients yet; scheduled sends go to no one until you add some.")

    if self_min := cfg.get("min_messages_threshold", 0):
        logger.info(
            "Activity threshold enabled (groups only): %d+ messages since last "
            "send required before the next scheduled send to a group.",
            self_min,
        )

    # Load every dialog before anything can send. Telethon can only send to a
    # user by bare numeric id if it has seen that user (their access hash is
    # cached in the session); without this, most DMs failed with "Could not
    # find the input entity". It also writes the chat list for the console.
    await automation.refresh_chats()

    automation.register_listeners()
    n_jobs = register_jobs(cfg.get("schedule", []), automation.make_fire_fn())
    logger.info("Registered %d scheduled job(s). Scheduler + listener running.", n_jobs)

    policy.trim_history()
    policy.write_runner_info("telegram")

    # Run the schedule loop alongside Telethon's update loop on the same loop.
    sched_task = asyncio.create_task(automation.schedule_loop())
    preview_task = asyncio.create_task(automation.preview_loop())
    sweep_task = asyncio.create_task(automation.sweep_loop())
    try:
        await sender.client.run_until_disconnected()
    finally:
        sched_task.cancel()
        preview_task.cancel()
        sweep_task.cancel()
        await sender.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="Telegram message scheduler.")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--send-test", action="store_true",
                        help="Send a test message to all enabled recipients and exit.")
    parser.add_argument("--send-now", action="store_true",
                        help="Send the real configured message+image to all enabled recipients now and exit.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Simulate the scheduler or send commands without sending Telegram messages (ntfy and logic still trigger).")
    parser.add_argument("--test-ntfy", action="store_true",
                        help="Send a safe test notification to the configured ntfy topic and exit.")
    parser.add_argument("--validate-schedule", action="store_true",
                        help="Validate schedule registration without connecting to Telegram or sending messages.")
    args = parser.parse_args()

    try:
        asyncio.run(async_main(args))
    except KeyboardInterrupt:
        logger.info("Received KeyboardInterrupt — shutting down gracefully.")


if __name__ == "__main__":
    main()
