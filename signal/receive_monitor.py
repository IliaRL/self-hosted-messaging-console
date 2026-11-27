"""
receive_monitor.py — Listen for incoming Signal direct messages and
forward them to ntfy.sh as push notifications.

Connects to the signal-cli REST API via WebSocket, alerts on direct
messages only (group messages are kept for Chats, never alerted), sending
a notification to ntfy for each. Runs alongside main.py.

Usage
-----
    python3 receive_monitor.py
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import logging.handlers
import os
import sys
import time
from pathlib import Path

import requests
import websockets

import group_activity
import message_store
import policy

# ── Configuration ──────────────────────────────────────────────────────────────
SIGNAL_API     = os.environ.get("SIGNAL_API", "http://127.0.0.1:8080")
SIGNAL_API_WS  = "ws" + SIGNAL_API[len("http"):]
PHONE_NUMBER   = os.getenv("SIGNAL_PHONE_NUMBER", "")
# No default: an unset topic means no alerts, never a guessable public one.
LOG_FILE       = "logs/receive_monitor.log"

# How long to wait before attempting to reconnect after a connection failure.
# Kept short (10 s) so DM notifications resume quickly when Docker restarts.
RECONNECT_WAIT = 10   # seconds


# ── Logging ────────────────────────────────────────────────────────────────────
# Initialise the activity DB as soon as the module loads so receive_monitor
# can start recording group messages immediately.
group_activity.init_db()


def setup_logging() -> None:
    Path(LOG_FILE).parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter(
        "%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    # 12 h rotation, one old file kept: no log line is older than 24 h.
    fh = logging.handlers.TimedRotatingFileHandler(
        LOG_FILE, when="H", interval=12, backupCount=1, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    root.addHandler(ch)


logger = logging.getLogger(__name__)


# ── Helpers ────────────────────────────────────────────────────────────────────
def with_files(data: dict) -> str:
    """A message's text, after one 📎 line per photo or file it carries, so a
    photo with no caption still counts (and alerts) as a message."""
    lines = [f"📎 {a.get('filename') or ('Photo' if str(a.get('contentType', '')).startswith('image/') else 'File')}"
             for a in data.get("attachments") or [] if isinstance(a, dict)]
    return "\n".join(lines + [data.get("message") or ""]).strip()


def keep_attachment(data: dict) -> str | None:
    """Save the message's first photo/video/file for the Chats tab (24 h,
    message_store.keep_file) and return its reference, or None.
    ponytail: first attachment only; an album shows its first item."""
    a = next((a for a in data.get("attachments") or [] if isinstance(a, dict) and a.get("id")), None)
    if not a or (a.get("size") or 0) > message_store.MEDIA_MAX:
        return None
    try:
        resp = requests.get(f"{SIGNAL_API}/v1/attachments/{a['id']}", timeout=30)
        resp.raise_for_status()
    except requests.RequestException as exc:
        logger.warning("Could not fetch an attachment: %s", type(exc).__name__)
        return None
    ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp",
           "video/mp4": ".mp4", "video/quicktime": ".mov",
           # voice notes arrive with no filename; the extension lets the console play them
           "audio/aac": ".aac", "audio/mp4": ".m4a", "audio/ogg": ".ogg", "audio/mpeg": ".mp3"}.get(a.get("contentType", ""), "")
    return message_store.keep_file(a.get("filename") or f"attachment{ext}", resp.content)


def group_chat(data: dict) -> str | None:
    """The group a message is in, as the ``group.…`` id that config.json,
    chats.json and the REST API use, or None. The WebSocket gives the inner
    base64 id; the REST id is that id base64-encoded once more."""
    gid = (data.get("groupInfo") or {}).get("groupId")
    return "group." + base64.b64encode(gid.encode()).decode() if gid else None


def keep_group(envelope: dict) -> bool:
    """Keep a group message, someone's or yours from the phone, for the Chats
    tab (24 h, like DMs). Never alerts. True if the envelope was a group
    message, so the DM handling below skips it."""
    sent = (envelope.get("syncMessage") or {}).get("sentMessage") or {}
    data = sent or envelope.get("dataMessage") or {}
    chat = group_chat(data)
    if not chat:
        return False
    text = with_files(data)
    if text:  # joins, renames and other group updates carry no text
        mine = bool(sent)
        message_store.add(chat, "group", (data.get("groupInfo") or {}).get("groupName") or "",
                          "out" if mine else "in", text,
                          mid=sent.get("timestamp") if mine else envelope.get("timestamp"),
                          quote=(data.get("quote") or {}).get("id"), file=keep_attachment(data),
                          sender=None if mine else envelope.get("sourceName") or envelope.get("sourceNumber") or "",
                          sender_id=None if mine else envelope.get("sourceNumber") or envelope.get("source"))
    return True


def process_envelope(envelope: dict) -> tuple[str, str, str] | None:
    """
    Analyzes the envelope and returns a tuple (sender_name, sender_number, message_text)
    if it is a direct message or a Note to Self. Otherwise returns None.
    """
    # Case 1: Direct incoming message from someone else
    data = envelope.get("dataMessage", {})
    if data and not data.get("groupInfo") and with_files(data):
        sender_name   = envelope.get("sourceName") or ""
        sender_number = envelope.get("sourceNumber") or envelope.get("source", "Unknown")
        return sender_name, sender_number, with_files(data)

    # Case 2: Note to Self (arrives as a syncMessage containing a sentMessage to our own number)
    sync = envelope.get("syncMessage", {})
    if sync:
        sent = sync.get("sentMessage", {})
        if sent and with_files(sent):
            dest = sent.get("destination") or sent.get("destinationNumber") or ""
            # If the message is destined for our own number, it's a Note to Self
            if dest == PHONE_NUMBER:
                sender_name   = "Note to Self"
                sender_number = PHONE_NUMBER
                message       = with_files(sent)
                return sender_name, sender_number, message

    return None


def sent_from_phone(envelope: dict) -> tuple[str, str, object, object] | None:
    """(number, text, timestamp, quoted timestamp) for a direct message you
    sent to someone else from another device, which reaches us as a sync copy.
    Groups and Note to Self excluded."""
    sent = (envelope.get("syncMessage") or {}).get("sentMessage") or {}
    dest = sent.get("destinationNumber") or sent.get("destination") or ""
    if not with_files(sent) or sent.get("groupInfo") or not dest or dest == PHONE_NUMBER:
        return None
    return dest, with_files(sent), sent.get("timestamp"), (sent.get("quote") or {}).get("id")


def apply_receipt(envelope: dict) -> bool:
    """Someone's phone saying it got or read your direct messages. Signal only
    sends read receipts for people who have them turned on. True if the
    envelope was a receipt (nothing else to do with it)."""
    receipt = envelope.get("receiptMessage")
    if not receipt:
        return False
    when = receipt.get("when") or envelope.get("timestamp")
    read = bool(receipt.get("isRead") or receipt.get("isViewed"))
    if when and (read or receipt.get("isDelivery")):
        message_store.receipt((envelope.get("sourceNumber"), envelope.get("sourceUuid"), envelope.get("source")),
                              receipt.get("timestamps") or [], when / 1000, read)
    return True


def apply_changes(envelope: dict) -> bool:
    """Reactions, edits and deletes-for-everyone in a direct or group chat,
    theirs or yours from the phone, applied to the messages kept for the Chats
    tab. True if the envelope was one of these (nothing else to do with it).
    ponytail: a group message keeps one reaction from others, the latest."""
    sync = (envelope.get("syncMessage") or {}).get("sentMessage") or {}
    if sync:
        data, chat, mine = sync, sync.get("destinationNumber") or sync.get("destination"), True
    else:
        data, chat, mine = envelope.get("dataMessage") or {}, envelope.get("sourceNumber") or envelope.get("source"), False
    edit = envelope.get("editMessage") or {}
    if edit and not mine:
        data = edit.get("dataMessage") or {}
    chat = group_chat(data) or chat
    if not chat:
        return False
    reaction, deleted = data.get("reaction"), data.get("remoteDelete")
    if reaction:
        message_store.react(chat, reaction.get("targetSentTimestamp"),
                            "" if reaction.get("isRemove") else reaction.get("emoji") or "", mine=mine)
    elif deleted:
        message_store.remove(chat, deleted.get("timestamp"))
    elif edit and not mine:
        # ponytail: edits made on your phone arrive as a sync edit signal-cli
        # shapes differently; they show unedited until that's wired up.
        message_store.edit(chat, edit.get("targetSentTimestamp"), with_files(data))
    else:
        return False
    return True


def send_ntfy() -> bool:
    """Push "You got a message on PlayStation" (PlayStation = Signal, so the alert
    never names it). No name, number or text ever goes to
    ntfy.sh — you read the message in the console's Chats tab."""
    # High priority: the iPhone ntfy app makes it time-sensitive, so Focus and
    # the notification summary don't hold it back.
    if policy.ntfy("PlayStation", "You got a message on PlayStation", "video_game", "high"):
        logger.info("New-message alert sent.")
        return True
    return False


# ── Listener health, for the console's Unread view ──────────────────────────────
HEARD_EVERY = 60   # seconds between writes of "heard"; busy groups send several a second
_heard_at = 0.0


def listening(up: bool) -> None:
    """Connected or not, and since when (logs/health.json "listener"). Signal
    keeps no copy to ask for later, so this is what tells you DMs are arriving."""
    global _heard_at
    now = time.time()
    _heard_at = now if up else _heard_at
    policy.set_health(listener={"up": up, "since": now, "heard": _heard_at or None})


def heard() -> None:
    """Something arrived from Signal (any envelope), at most once a minute."""
    global _heard_at
    now = time.time()
    if now - _heard_at >= HEARD_EVERY:
        _heard_at = now
        policy._update_health(lambda d: d.update(listener={**(d.get("listener") or {"up": True, "since": now}), "heard": now}))


# ── WebSocket listener ─────────────────────────────────────────────────────────
async def listen() -> None:
    """
    Connect to the Signal WebSocket and process incoming messages.

    Uses an explicit retry loop with ``RECONNECT_WAIT`` instead of the
    ``websockets.connect`` async-generator pattern, which applies its own
    exponential back-off (up to 90 s).  Our fixed 10 s retry means DM
    notifications resume within seconds when Docker restarts.
    """
    ws_url = f"{SIGNAL_API_WS}/v1/receive/{PHONE_NUMBER}"
    logger.info("Connecting to the Signal API WebSocket.")

    while True:
        try:
            async with websockets.connect(
                ws_url,
                ping_interval=30,
                ping_timeout=10,
                open_timeout=10,
            ) as websocket:
                logger.info("Connected. Listening for direct messages...")
                listening(True)
                async for raw in websocket:
                    heard()
                    try:
                        payload  = json.loads(raw)
                        envelope = payload.get("envelope", {})

                        # ── Track group activity (silent — no ntfy) ──────────
                        data       = envelope.get("dataMessage", {})
                        group_info = data.get("groupInfo") if data else None
                        if group_info and data.get("message"):
                            raw_gid = group_info.get("groupId", "")
                            if raw_gid:
                                group_activity.record_group_message(raw_gid)

                        # ── Delivered / read (Chats tab only) ────────────────
                        if apply_receipt(envelope):
                            continue

                        # ── Reactions, edits, deletes (Chats tab only) ───────
                        if apply_changes(envelope):
                            continue

                        # ── Group messages (Chats tab only, no alert) ────────
                        if keep_group(envelope):
                            continue

                        # ── DMs you sent from your phone (Chats tab only) ────
                        sent = sent_from_phone(envelope)
                        if sent:
                            dest, message, ts, quote = sent
                            sync = (envelope.get("syncMessage") or {}).get("sentMessage") or {}
                            message_store.add(dest, "dm", "", "out", message, mid=ts, quote=quote,
                                              file=keep_attachment(sync))
                            continue

                        # ── Forward direct messages to ntfy ──────────────────
                        result = process_envelope(envelope)
                        if not result:
                            continue

                        sender_name, sender_number, message = result
                        # The alert first, in the background: saving the message
                        # (and fetching its file) must never hold it back or stop it.
                        asyncio.get_running_loop().run_in_executor(None, send_ntfy)

                        group_activity.record_dm_sender(sender_number, sender_name)
                        # Kept 24 h for the console's Chats tab (message_store).
                        src = data or (envelope.get("syncMessage") or {}).get("sentMessage") or {}
                        message_store.add(sender_number, "dm", sender_name, "in", message,
                                          mid=envelope.get("timestamp"), quote=(data.get("quote") or {}).get("id"),
                                          file=keep_attachment(src))

                    except (json.JSONDecodeError, KeyError) as exc:
                        logger.warning("Could not parse an envelope: %s", type(exc).__name__)

        except websockets.ConnectionClosed as exc:
            logger.warning(
                "WebSocket connection closed (%s). Reconnecting in %ds...",
                exc, RECONNECT_WAIT,
            )
        except (ConnectionRefusedError, OSError) as exc:
            # signal-cli not yet up
            logger.warning(
                "Cannot connect to Signal API (%s). Reconnecting in %ds...",
                exc, RECONNECT_WAIT,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Unexpected error in listener (%s). Reconnecting in %ds...",
                exc, RECONNECT_WAIT,
            )

        listening(False)
        await asyncio.sleep(RECONNECT_WAIT)


# ── Entry point ────────────────────────────────────────────────────────────────
def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Signal direct-message ntfy forwarder.")
    parser.add_argument(
        "--test-ntfy",
        action="store_true",
        help="Send a safe test notification to the configured ntfy topic and exit.",
    )
    args = parser.parse_args()

    setup_logging()

    if args.test_ntfy:
        ok = send_ntfy()
        sys.exit(0 if ok else 1)

    if not PHONE_NUMBER:
        logger.error(
            "SIGNAL_PHONE_NUMBER environment variable is not set. "
            "Export it before running this script."
        )
        sys.exit(1)

    logger.info("Signal receive monitor starting up.")
    try:
        asyncio.run(listen())
    except KeyboardInterrupt:
        logger.info("Received KeyboardInterrupt — shutting down gracefully.")
    finally:
        listening(False)


if __name__ == "__main__":
    main()
