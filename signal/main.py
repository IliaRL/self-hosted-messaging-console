"""
main.py — Entry point for the Signal automation scheduler.

Usage
-----
    python main.py [--config config.json] [--send-test]

Flags
-----
--config PATH    Path to the JSON config file (default: config.json).
--send-test      Send a one-shot test message to every enabled group and exit.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import logging.handlers
import re
import shutil
import sys
import threading
import time
from datetime import date
from pathlib import Path

import schedule

from config_loader import load_config
from scheduler import register_jobs
from signal_client import SignalAPIError, SignalClient
import group_activity
import message_store
import policy


# ──────────────────────────────────────────────────────────────────────────────
# Logging setup
# ──────────────────────────────────────────────────────────────────────────────

def setup_logging(log_cfg: dict) -> None:
    """Configure root logger with both console and rotating-file handlers."""
    log_level = getattr(logging, log_cfg.get("level", "INFO").upper(), logging.INFO)
    log_file = log_cfg.get("log_file", "logs/signal_automation.log")

    Path(log_file).parent.mkdir(parents=True, exist_ok=True)

    fmt = logging.Formatter(
        "%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root = logging.getLogger()
    root.setLevel(log_level)

    # Console handler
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


logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

def build_client(cfg: dict) -> SignalClient:
    """Construct a SignalClient from configuration."""
    api_cfg = cfg["api"]
    phone = cfg["account"]["phone_number"]

    if not phone:
        logger.error(
            "SIGNAL_PHONE_NUMBER environment variable is not set. "
            "Export it before running this script."
        )
        sys.exit(1)

    return SignalClient(
        base_url=api_cfg["base_url"],
        phone_number=phone,
        timeout=api_cfg.get("timeout_seconds", 15),
    )


def wait_for_api(client: SignalClient, base_url: str, poll_seconds: int = 15) -> None:
    """
    Block indefinitely until the Signal REST API is reachable.

    This replaces a hard sys.exit(1) so the process stays alive and naturally
    recovers when signal-cli comes back up — without requiring a supervisor
    to crash-restart the service.

    Parameters
    ----------
    client:
        The SignalClient whose ``is_healthy()`` is used as the probe.
    base_url:
        Used only for log messages.
    poll_seconds:
        Seconds to sleep between each probe attempt.
    """
    if client.is_healthy():
        return

    logger.warning(
        "Signal API at '%s' is not reachable (signal-cli may still be starting). "
        "Will retry every %ds until it is available — no restart needed.",
        base_url,
        poll_seconds,
    )

    attempt = 0
    while not client.is_healthy():
        attempt += 1
        # Log verbosely only on first attempt, then every ~5 min to avoid log spam.
        if attempt % 20 == 0:
            logger.warning(
                "Still waiting for Signal API (attempt %d, %ds elapsed)…",
                attempt,
                attempt * poll_seconds,
            )
        time.sleep(poll_seconds)

    logger.info(
        "Signal API is now healthy at %s (recovered after %d probe(s), ~%ds).",
        base_url,
        attempt,
        attempt * poll_seconds,
    )


def _ntfy(title: str, body: str, priority: str, tags: str) -> bool:
    """Content-free alert to ntfy.sh, with retries (policy.ntfy). Never a
    name, number, group or message text."""
    return policy.ntfy(title, body, tags, priority)


def send_ntfy_sent_alert() -> bool:
    """A scheduled group message went out."""
    return _ntfy("PlayStation", "Scheduled message sent.", "default", "outbox_tray,white_check_mark")


UNPOSTABLE = ("skipped:admins-only", "skipped:not-member")


def run_alert(outcomes: list[str]) -> bool:
    """One alert per run, not per group: ntfy.sh allows 250 a day per IP,
    shared with the incoming-message alerts, and a half-hourly schedule to many
    groups used it all — which silenced every alert, incoming ones included.
    Counts the run's outcomes as "Sent to X of Y groups"; a failure makes the
    alert high priority. A run where every group was skipped sends nothing."""
    outcomes = [o for o in outcomes if o not in UNPOSTABLE]   # not part of the audience
    sent = sum(o in ("sent", "dry-run") for o in outcomes)
    failed = sum(o.startswith("failed") for o in outcomes)
    if not (sent or failed):
        return False
    body = f"Sent to {sent} of {len(outcomes)} group{'s' if len(outcomes) != 1 else ''}."
    if failed:
        body += f" {failed} failed, details in the console."
        return _ntfy("PlayStation", body, "high", "rotating_light")
    return _ntfy("PlayStation", body, "default", "outbox_tray,white_check_mark")


def validate_schedule(cfg: dict) -> int:
    """Register configured jobs with a no-op sender and return the job count."""
    schedule.clear()
    return register_jobs(cfg.get("schedule", []), lambda *_args: None)


def make_send_fn(client: SignalClient, groups: list[dict], min_messages: int = 0, dry_run: bool = False):
    """
    Return a wrapper around client.send_message that:
    - Checks the group activity threshold before sending (skips if not met).
    - Records the send timestamp after a successful delivery.
    - Catches and logs errors to keep the scheduler alive on failures.

    Parameters
    ----------
    min_messages:
        Minimum number of messages the group must have received since the
        last automated send before this send is allowed.  0 = always send.
    dry_run:
        If True, log the send and notify ntfy, but do not call the Signal REST API.
    """
    def send(group_id: str, message: str, files: list[str] | str | None, bypass_threshold: bool = False) -> str:
        """Deliver to one group and return an outcome code for the send
        history: "sent", "dry-run", "skipped:threshold" or "failed:<kind>"."""
        files = [files] if isinstance(files, str) else list(files or [])
        # ── Activity threshold gate ───────────────────────────────────────────
        if min_messages > 0 and not bypass_threshold:
            count = group_activity.count_since_last_send(group_id)
            if count < min_messages:
                logger.info(
                    "Skipping a group — only %d message(s) since last send "
                    "(threshold: %d).",
                    count, min_messages,
                )
                return "skipped:threshold"

        try:
            # Validate that every attachment actually exists even in dry run
            for f in files:
                if not Path(f).is_file():
                    raise FileNotFoundError(f"Image not found: {Path(f).resolve()}")

            if dry_run:
                logger.info("[DRY-RUN] Would send a scheduled message to a group.")
            else:
                sent = client.send_message(group_id, message, files)
                logger.info("Scheduled message delivered to a group.")
                # Shown in the group's thread in Chats. ponytail: the files are a
                # 📎 label, not one copy per group of a send to many groups.
                label = ", ".join(Path(f).name for f in files)
                message_store.add(group_id, "group", "", "out",
                                  f"📎 {label}\n{message}".strip() if files else message,
                                  mid=(sent or {}).get("timestamp"))

            # Record the send so the next threshold check counts only
            # messages received *after* this point.
            group_activity.record_send(group_id)

            return "dry-run" if dry_run else "sent"

        except FileNotFoundError:
            logger.error("Image attachment missing.")
            return "failed:image"
        except SignalAPIError as exc:
            # A timeout here does NOT mean undelivered — signal-cli has been
            # observed returning 201 well after the client gave up. Check the
            # group before re-sending by hand, or it gets the message twice.
            logger.error("Failed to send message: %s", exc.reason or type(exc.__cause__ or exc).__name__)
            if exc.status == 429:
                save_challenge(exc)
                return "failed:rate-limited"
            return "failed:api"
        except Exception as exc:  # noqa: BLE001
            logger.error("Unexpected error while sending message: %s", type(exc).__name__)
            return f"failed:{type(exc).__name__}"

    return send


TEST_MESSAGE = "🤖 Signal automation test message — it works!"


DIRECT = ("reply", "expire", "react", "edit", "delete", "join", "seen", "find", "captcha")
GROUP_INVITE = re.compile(r"\A(?:https|sgnl)://signal\.group/#[A-Za-z0-9_-]+\Z")
USERNAME = re.compile(r"\A[a-z_][a-z0-9_]{2,31}\.\d{2,9}\Z")  # as the console sends it (linkinfo.FIND)


def pace(cfg: dict, first: bool, client: SignalClient | None, slow: int = 1) -> None:
    """The pacing wait between two groups of one send. A paced send to many
    groups takes many minutes, so chat replies, reactions, edits and deletes
    from the console are handled during the wait instead of after it. Sends
    to groups ("now"/"test") stay queued for the main loop."""
    deadline = time.monotonic() + (0 if first else policy.pacing_delay(cfg) * slow)
    while True:
        for req in policy.take_control_requests(DIRECT):
            _direct(client, req)
        left = deadline - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(5, left))


def serve_direct(client: SignalClient | None, stop: threading.Event, every: float = 1.0) -> None:
    """Chat replies, reactions, edits and deletes from the console, on their own
    thread. The main loop sleeps 15 s between looks and sends to groups one by
    one, and one big group can take over a minute in signal-cli, so a reply
    used to wait behind it. Sends to groups ("now"/"test") stay with the main
    loop. take_control_requests claims each file, so nothing runs twice."""
    while not stop.is_set():
        try:
            for req in policy.take_control_requests(DIRECT):
                _direct(client, req)
        except Exception as exc:  # noqa: BLE001 — the thread must outlive any one request
            logger.error("Console request thread: %s", type(exc).__name__)
        stop.wait(every)


def _direct(client: SignalClient | None, req: dict) -> None:
    try:
        if req["kind"] == "seen":   # opened in the console: may go at keep_hours now
            message_store.seen(req.get("marks") if isinstance(req.get("marks"), dict) else {})
            return
        if req["kind"] == "find":
            find_person(client, req)
            return
        direct_request(client, req)
    except Exception as exc:  # noqa: BLE001 — never let one request stop the loop
        # type only: a SignalAPIError can echo the request body
        logger.error("Console %s request failed: %s", req["kind"], type(exc).__name__)


# A 429 can be about one recipient (Signal's spam check on someone who hasn't
# accepted your messages) or the whole account. Two in a row in one run look
# like the account: the run stops and scheduled group sends pause for an hour
# (carrying on makes it worse). A reply's 429 never pauses anything.
# ponytail: fixed 1 h pause and a 2-in-a-row rule; Signal doesn't say which or how long.
RATE_LIMIT_PAUSE = 3600
CHALLENGE_FILE = Path("logs/signal_challenge.json")
_paused_until = 0.0


def save_challenge(exc: SignalAPIError) -> bool:
    """Keep a 429's captcha challenge token (owner-only: it's what lifts the limit)."""
    tokens = getattr(exc, "challenge_tokens", None)
    if tokens:
        CHALLENGE_FILE.parent.mkdir(exist_ok=True)
        CHALLENGE_FILE.write_text(json.dumps({"at": time.time(), "challenge_tokens": tokens}))
        CHALLENGE_FILE.chmod(0o600)
    return bool(tokens)


CAPTCHA = re.compile(r"\A(?:signalcaptcha://)?([A-Za-z0-9._-]{20,8000})\Z")  # as the console checks it


def solve_captcha(client: SignalClient, captcha) -> str:
    """Hand Signal a captcha the console pasted, for the challenge a 429 left;
    the note to show in the chat. Neither the captcha nor the token is logged."""
    m = CAPTCHA.match(captcha.strip() if isinstance(captcha, str) else "")
    try:
        tokens = json.loads(CHALLENGE_FILE.read_text())["challenge_tokens"]
    except (OSError, ValueError, KeyError):
        tokens = []
    if not tokens:
        return "Signal isn't asking for a captcha now. Send your message again."
    if not m:
        return "That isn't the captcha link. Copy the Open Signal link from the captcha page."
    try:
        client.submit_captcha(tokens[0], m.group(1))
    except SignalAPIError as exc:
        logger.error("Captcha refused: %s", exc.reason or type(exc.__cause__ or exc).__name__)
        return ("Signal didn't take that captcha. They expire within minutes: solve a new one and paste its"
                " link again.")
    CHALLENGE_FILE.unlink(missing_ok=True)
    logger.info("Captcha accepted.")
    return "Signal took the captcha. Send your message again."


def rate_limited() -> None:
    global _paused_until
    first = time.time() >= _paused_until
    _paused_until = time.time() + RATE_LIMIT_PAUSE
    tokens = CHALLENGE_FILE.exists()
    if first:
        logger.warning("Signal is rate-limiting this account%s; scheduled group sends paused for %d min.",
                       " and wants a captcha" if tokens else "", RATE_LIMIT_PAUSE // 60)
        _ntfy("PlayStation", "Signal is limiting this account. Group sends paused for an hour"
              + (", and it wants a captcha (see the console)." if tokens else "."), "high", "warning")


def sends_paused() -> bool:
    return time.time() < _paused_until


def cannot_post(client: SignalClient | None) -> dict[str, str]:
    """Groups this account can't post in right now, id → reason: "not-member"
    (removed or left) or "admins-only" (only admins can send). Sending to them
    always fails, which made every run's alert "N failed" at high priority.
    One group-list call per run; if it fails, nothing is skipped."""
    if client is None:
        return {}
    try:
        groups = client.list_groups()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not check group permissions: %s", type(exc).__name__)
        return {}
    return {g["id"]: why for g in groups if (why := post_reason(g, client.phone_number))}


def post_reason(g: dict, me: str) -> str:
    """Why this account can't post in a group, or "" if it can."""
    if me not in (g.get("members") or []):
        return "not-member"
    if (g.get("permissions") or {}).get("send_messages") == "only-admins" and me not in (g.get("admins") or []):
        return "admins-only"
    return ""


def make_fire_fn(cfg: dict, send, groups: list[dict], client: SignalClient | None = None):
    """Return fire(slot_index, slot) for the scheduler: the slot's message to
    its targeted, unpaused groups one at a time, paced, with every outcome
    recorded in logs/sends.jsonl."""
    def fire(index: int, slot: dict) -> None:
        today = date.today()
        if not policy.fires_today(slot, today):
            return
        audience = policy.recipients_for(slot, groups)
        if policy.blackout(cfg, today):
            logger.info("Send time %d skipped: %s is a blackout date.", index + 1, today)
            for g in audience:
                policy.record(index, g, "skipped:blackout")
            return
        # slow: after Signal refuses one group, the rest of the run waits longer
        # between groups (2x, then 4x, at most 8x); the next run starts normal.
        first, outcomes, slow = True, [], 1
        if sends_paused():
            logger.info("Send time %d skipped: Signal is rate-limiting this account.", index + 1)
            for g in audience:
                policy.record(index, g, "skipped:rate-limited")
            return
        blocked = cannot_post(client)
        for g in audience:
            if sends_paused():   # a 429 during this run: leave the rest
                policy.record(index, g, "skipped:rate-limited")
                outcomes.append("skipped:rate-limited")
                continue
            if policy.paused(g, today) or g["id"] in blocked:
                outcome = f"skipped:{blocked.get(g['id'], 'paused')}"
                policy.record(index, g, outcome)
                outcomes.append(outcome)
                continue
            pace(cfg, first, client, slow)
            outcome = send(g["id"], slot["message"], policy.media(slot),
                           bypass_threshold=policy.bypasses_threshold(g))
            policy.record(index, g, outcome)
            if outcome == "failed:rate-limited":
                slow = min(slow * 2, 8)
                if outcomes[-1:] == ["failed:rate-limited"]:
                    rate_limited()
            outcomes.append(outcome)
            if not outcome.startswith("skipped"):
                first = False
        run_alert(outcomes)

    return fire


def handle_control(cfg: dict, send, client: SignalClient | None = None) -> None:
    """Run any requests the console dropped in control/: "now"/"test" sends
    to groups, and "reply"/"expire"/"react"/"edit"/"delete" for one person's
    direct chat."""
    slots = cfg.get("schedule", [])
    for req in policy.take_control_requests():
        kind = req["kind"]
        if kind in DIRECT:
            _direct(client, req)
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
        targets = policy.request_recipients(req, slot, cfg.get("groups", []), date.today())
        logger.info("Console %s request: %d group(s).", kind, len(targets))
        first, outcomes = True, []
        for g in targets:
            pace(cfg, first, client)
            first = False
            # Manual sends always go out regardless of activity (as --send-now).
            outcomes.append(send(g["id"], message, files, bypass_threshold=True))
            policy.record(label, g, outcomes[-1])
        run_alert(outcomes)


def find_person(client: SignalClient | None, req: dict) -> None:
    """Someone to start a chat with, by Signal username, for the console's New
    chat. The answer goes to logs/lookups.json; the username is never logged.
    Unreachable daemon: nothing saved, and the console says to try again."""
    q = str(req.get("query") or "")
    if client is None or not USERNAME.match(q):
        logger.warning("Console lookup has no valid username (or this is a dry run) — ignored.")
        return
    found = client.find_username(q)
    policy.save_lookup(q, {"found": True, "id": found["id"], "name": q} if found else {"found": False, "reason": "none"})
    logger.info("Console lookup done.")


def direct_request(client: SignalClient | None, req: dict) -> None:
    """A typed reply, or a disappearing-message timer, for one number. The
    reply text is never logged; it is kept 24 h for the console's Chats tab."""
    to = str(req.get("to") or "").strip()
    if client is None or not to:
        logger.warning("Console %s request has no number (or this is a dry run) — ignored.", req["kind"])
        return
    name = message_store.name_of(to) or policy.found_name(to)
    if req["kind"] in ("react", "edit", "delete"):
        message_action(client, to, req)
        return
    if req["kind"] == "join":
        join_group(client, to, name, req.get("url"))
        return
    if req["kind"] == "captcha":
        message_store.add(to, "dm", name, "note", solve_captcha(client, req.get("captcha")))
        return
    if req["kind"] == "reply":
        text = req.get("text") or ""
        paths = policy.chat_files(req)
        try:
            if not isinstance(text, str) or not (text.strip() or paths):
                logger.warning("Console reply has no text or file — ignored.")
                return
            quoted = message_store.get(to, req["quote"]) if req.get("quote") else None
            try:
                # several files go as one message, as the Signal app sends them
                sent = client.send_message(to, text, [str(p) for p in paths] or None, quote=quoted and {
                    "timestamp": quoted["mid"], "author": _author(client, to, quoted), "message": quoted["text"]})
            except SignalAPIError as exc:
                # Shown in the thread, so a failed reply never just vanishes.
                # ponytail: a note, not the reply itself; type it again to retry.
                captcha = exc.status == 429 and save_challenge(exc)
                message_store.add(to, "dm", name, "note",
                                  "Signal held this reply back: it wants a captcha first, its spam check on messaging"
                                  " someone new. Solve it in the bar below, then send again." if captcha else
                                  "Signal held this reply back (429): too many messages to this person, or its spam"
                                  " check. Try again later." if exc.status == 429 else
                                  f"Your reply didn't go through ({exc.reason or 'no answer from Signal'}). Send it again.")
                policy.record("reply", {"id": to, "name": name}, "failed:api")
                logger.error("Console reply failed: %s", exc.reason or type(exc.__cause__ or exc).__name__)
                return
            # mid = Signal's timestamp, the same id the phone's sync copy carries.
            # One row per file so the thread shows each; the text and mid go with the first.
            for i, p in enumerate(paths or [None]):
                message_store.add(to, "dm", name, "out", f"📎 {p.name}\n{text if i == 0 else ''}".strip() if p else text,
                                  mid=(sent or {}).get("timestamp") if i == 0 else None,
                                  quote=quoted and quoted["mid"] if i == 0 else None,
                                  file=p and message_store.keep_file(p.name, src=p))
            policy.record("reply", {"id": to, "name": name}, "sent")
            logger.info("Console reply sent%s.", f" with {len(paths)} file(s)" if paths else "")
        finally:
            for p in paths:  # sent or refused, the uploads never outlive the request
                policy.drop_chat_file(p)
        return
    seconds = req.get("seconds")
    if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds < 0:
        logger.warning("Console disappearing-timer request has no valid duration — ignored.")
        return
    client.set_expiration(to, name, seconds)
    message_store.add(to, "dm", name, "note",
                      f"Disappearing messages set to {_duration(seconds)}." if seconds
                      else "Disappearing messages turned off.")
    logger.info("Disappearing-message timer changed from the console.")


def join_group(client: SignalClient, chat: str, name: str, link) -> None:
    """Join from an invite link posted in *chat*, and say how it went in that
    thread. The link is never logged or stored by this."""
    if not isinstance(link, str) or not GROUP_INVITE.match(link):
        logger.warning("Console join request has no valid invite link — ignored.")
        return
    try:
        result = client.join_group(link)
    except SignalAPIError as exc:
        logger.error("Console join request failed: %s", type(exc).__name__)
        note = "Couldn't join that group. The link may have been reset, or you may already be in it."
    else:
        logger.info("Console join request done.")
        added = write_group_list(client)  # or a new group wouldn't show for up to an hour
        note = ("Asked to join that group. An admin has to approve you." if result.get("onlyRequested")
                else "Joined that group. It's in your Groups list"
                + (" and now gets your scheduled messages." if added else "."))
    message_store.add(chat, "group", name, "note", note)


def _author(client: SignalClient, to: str, row: dict) -> str:
    return client.phone_number if row["dir"] == "out" else to


def message_action(client: SignalClient, to: str, req: dict) -> None:
    """React to, edit or delete-for-everyone one stored message. The console
    names it by mid only; who wrote it and what it said come from the store."""
    kind, row = req["kind"], message_store.get(to, req.get("mid"))
    if row is None or row["dir"] not in ("in", "out"):
        logger.warning("Console %s request names no message from the last 24 h — ignored.", kind)
        return
    ts = int(row["mid"])
    if kind == "react":
        emoji = req.get("emoji") or ""
        if emoji:
            client.react(to, _author(client, to, row), ts, emoji)
        elif row.get("react_me"):
            client.react(to, _author(client, to, row), ts, row["react_me"], remove=True)
        message_store.react(to, ts, emoji, mine=True)
    elif row["dir"] != "out":
        logger.warning("Console %s request: only your own messages can be changed — ignored.", kind)
        return
    elif kind == "edit":
        text = req.get("text") or ""
        if not isinstance(text, str) or not text.strip():
            logger.warning("Console edit has no text — ignored.")
            return
        client.send_message(to, text, edit_timestamp=ts)
        message_store.edit(to, ts, text)
    else:
        client.remote_delete(to, ts)
        message_store.remove(to, ts, placeholder=False)
    logger.info("Console %s request done.", kind)


def _duration(seconds: int) -> str:
    for unit, size in (("week", 604800), ("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds % size == 0:
            n = seconds // size
            return f"{n} {unit}{'s' if n != 1 else ''}"
    return f"{seconds} seconds"


KNOWN_GROUPS = Path("logs/known_groups.json")
# (the running scheduler's group list, its config file). None leaves the config
# alone: a dry run, or a one-shot.
_recipients: tuple[list[dict], str] | None = None


def _write_known(ids) -> None:
    tmp = KNOWN_GROUPS.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(ids)) + "\n", encoding="utf-8")
    tmp.replace(KNOWN_GROUPS)


def add_new_groups(mine: list[dict]) -> int:
    """Turn on the scheduled message for any group joined since the last look,
    in config.json and in the running scheduler, and return how many.

    "Joined" means new to KNOWN_GROUPS, not just missing from the recipients:
    a group you were already in, or took off the list yourself, stays off it.
    The first run only notes what you're in, and adds nothing."""
    if _recipients is None:
        return 0
    live, config_path = _recipients
    ids = {g["id"] for g in mine}
    try:
        known = set(json.loads(KNOWN_GROUPS.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        known = None
    try:
        if known is None:
            _write_known(ids)
            return 0
        new = [g for g in mine if g["id"] not in known]
        if not new:
            return 0
        # Raw JSON, never the loaded config: that has ${ENV_VAR}s filled in.
        config = Path(config_path)
        before = config.read_bytes()
        raw = json.loads(before)
        have = {str(g.get("id")) for g in raw.setdefault("groups", [])}
        added = [{"id": g["id"], "name": g.get("name") or "", "enabled": True} for g in new if g["id"] not in have]
        if added:
            raw["groups"] += added
            config.with_name(f"{config.name}.{time.time_ns()}.bak").write_bytes(before)  # restorable in the console
            tmp = config.with_name(f"{config.name}.tmp")
            tmp.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            shutil.copymode(config, tmp)
            tmp.replace(config)
            live.extend(added)
        _write_known(known | ids)
    except (OSError, ValueError) as exc:
        logger.warning("Could not add a new group to the recipients: %s", type(exc).__name__)
        return 0
    for g in added:
        message_store.add(g["id"], "group", g["name"], "note",
                          "You joined this group, so it now gets your scheduled messages. "
                          "You can turn that off under Recipients.")
    if added:
        logger.info("Added %d newly joined group(s) to the recipients.", len(added))
    return len(added)


LIST_EVERY = 300   # seconds between group/contact list refreshes (logs/chats.json)


def fill_sender_ids(client: SignalClient) -> None:
    """Group messages kept before each one carried its sender's id get one,
    so the console can message them: the one member of that group whose
    profile name is the sender's name. Two members with that name: left alone.
    ponytail: once at startup (the profile list takes ~35 s); new messages bring their own id."""
    try:
        groups = client.list_groups()
        people = client.list_contacts(all_recipients=True, timeout=300)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not look up group members' names: %s", type(exc).__name__)
        return
    name = {str(k): contact_name(c) for c in people for k in (c.get("number"), c.get("uuid")) if k}
    for g in groups:
        by_name: dict[str, list] = {}
        for m in g.get("members") or []:
            if name.get(str(m)):
                by_name.setdefault(name[str(m)], []).append(m)
        message_store.fill_sender_ids(g["id"], {n: ms[0] for n, ms in by_name.items() if len(ms) == 1})
    logger.info("Filled in group senders' ids for the console.")

def write_group_list(client: SignalClient) -> int:
    """Groups and contacts for the console's pickers (logs/chats.json), and any
    newly joined group for the scheduled message. Returns how many were added."""
    try:
        groups = client.list_groups()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not list Signal groups for the console: %s", type(exc).__name__)
        return 0
    # signal-cli also returns groups you've left, and ones where an admin hasn't
    # approved you yet. Neither has you as a member.
    groups = [g for g in groups if g.get("id") and client.phone_number in (g.get("members") or [])
              and not g.get("blocked")]
    try:
        contacts = client.list_contacts()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not list Signal contacts for the console: %s", type(exc).__name__)
        contacts = []
    policy.write_chats([
        {"id": g["id"], "name": g.get("name") or "", "type": "group", "members": len(g["members"]),
         # the console's Recipients tab shows why a group can't be sent to
         **({"post": why} if (why := post_reason(g, client.phone_number)) else {}),
         **({"invite": invite_key(g["invite_link"])} if invite_key(g.get("invite_link")) else {})}
        for g in groups
    ] + [
        {"id": c["number"], "type": "dm", "sub": c["number"], "name": contact_name(c)}
        for c in contacts if c.get("number") and not c.get("blocked")
    ])
    return add_new_groups(groups)


def invite_key(link) -> str:
    """A fingerprint of a group's invite link, so the console can tell an invite
    posted somewhere is to a group you're in. The link itself is never written:
    anyone holding it can join."""
    if not isinstance(link, str) or not GROUP_INVITE.match(link):
        return ""
    return hashlib.sha256(link.split("#", 1)[1].encode()).hexdigest()


def contact_name(c: dict) -> str:
    """The first name signal-cli has for a contact, as text. Newer versions
    return nickname and profile as {name, given_name, family_name} objects."""
    for v in (c.get("name"), c.get("profile_name"), c.get("nickname"), c.get("profile"), c.get("username")):
        if isinstance(v, dict):
            v = v.get("name") or " ".join(x for x in (v.get("given_name"), v.get("family_name") or v.get("lastname")) if x)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def run_test(client: SignalClient, cfg: dict, dry_run: bool = False) -> None:
    """Send a one-shot test message to every enabled group and exit."""
    groups = [g for g in cfg["groups"] if g.get("enabled", True)]
    if not groups:
        logger.warning("No enabled groups found in config.")
        return

    send = make_send_fn(client, cfg.get("groups", []), dry_run=dry_run)
    outcomes = []
    for group in groups:
        logger.info("TEST: sending to a group%s.", " (DRY-RUN)" if dry_run else "")
        outcomes.append(send(group["id"], TEST_MESSAGE, [], bypass_threshold=True))
    run_alert(outcomes)


def run_now(client: SignalClient, cfg: dict, dry_run: bool = False) -> None:
    """
    Send the real configured message and image to every enabled group right
    now, then exit.  Uses the first enabled schedule slot for the message
    and image_path — since all slots share the same content, this always
    sends the current MESSAGE.md content.
    """
    groups = [g for g in cfg["groups"] if g.get("enabled", True)]
    if not groups:
        logger.warning("No enabled groups found in config.")
        return

    slots = [s for s in cfg.get("schedule", []) if s.get("enabled", True)]
    if not slots:
        logger.error("No enabled schedule slots found in config.")
        return

    message    = slots[0]["message"]
    files      = policy.media(slots[0])

    send = make_send_fn(client, cfg.get("groups", []), dry_run=dry_run)
    outcomes = []
    for group in groups:
        logger.info("SEND-NOW: sending to a group%s.", " (DRY-RUN)" if dry_run else "")
        # bypass_threshold=True — manual sends always go out regardless of activity
        outcomes.append(send(group["id"], message, files, bypass_threshold=True))
    run_alert(outcomes)


# ──────────────────────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Signal group message scheduler.")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument(
        "--send-test",
        action="store_true",
        help="Send a test message to all enabled groups and exit.",
    )
    parser.add_argument(
        "--send-now",
        action="store_true",
        help="Send the real configured message and image to all enabled groups now and exit.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate the scheduler or send commands without sending Signal messages (ntfy and logic still trigger).",
    )
    parser.add_argument(
        "--test-ntfy",
        action="store_true",
        help="Send a safe scheduled-send notification to the configured ntfy topic and exit.",
    )
    parser.add_argument(
        "--validate-schedule",
        action="store_true",
        help="Validate schedule registration without contacting Signal or sending messages.",
    )
    args = parser.parse_args()

    # ── Load config ──────────────────────────────────────────────────────────
    try:
        cfg = load_config(args.config)
        message_store.set_keep_hours(cfg.get("keep_hours", 24))
    except (FileNotFoundError, ValueError) as exc:
        # Logging not set up yet — print to stderr
        print(f"[FATAL] Could not load config: {exc}", file=sys.stderr)
        sys.exit(1)

    setup_logging(cfg.get("logging", {}))
    logger.info("Signal automation starting up.")
    if args.dry_run:
        logger.info("DRY RUN mode active: actual message delivery to Signal will be bypassed.")

    if args.test_ntfy:
        if send_ntfy_sent_alert():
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

    # ── Build client ─────────────────────────────────────────────────────────
    client = build_client(cfg)

    # ── Initialise activity tracking DB ──────────────────────────────────────
    group_activity.init_db()

    # ── Wait for API (replaces hard sys.exit — process stays alive) ──────────
    # This handles signal-cli starting slowly after a reboot or wake.
    wait_for_api(client, cfg["api"]["base_url"])
    logger.info("Signal API is healthy at %s.", cfg["api"]["base_url"])

    # ── One-shot test mode ────────────────────────────────────────────────────
    if args.send_test:
        run_test(client, cfg, dry_run=args.dry_run)
        logger.info("Test complete. Exiting.")
        return

    # ── Send real message now and exit ────────────────────────────────────────
    if args.send_now:
        run_now(client, cfg, dry_run=args.dry_run)
        logger.info("Send-now complete. Exiting.")
        return

    # ── Register scheduled jobs ───────────────────────────────────────────────
    enabled_groups = [g for g in cfg["groups"] if g.get("enabled", True)]
    if not enabled_groups:
        # A fresh install has none yet: keep running so the group list reaches
        # the console, where you pick who gets the message.
        logger.warning("No enabled groups yet; scheduled sends go to no one until you add some.")

    min_messages = cfg.get("min_messages_threshold", 0)
    if min_messages > 0:
        logger.info(
            "Activity threshold enabled: groups need %d+ messages since last "
            "send before the next scheduled send is allowed.",
            min_messages,
        )

    send_fn = make_send_fn(client, cfg.get("groups", []), min_messages=min_messages, dry_run=args.dry_run)
    n_jobs = register_jobs(cfg.get("schedule", []), make_fire_fn(cfg, send_fn, cfg.get("groups", []),
                                                                      None if args.dry_run else client))
    logger.info("Registered %d scheduled job(s). Scheduler is running.", n_jobs)

    policy.trim_history()
    policy.write_runner_info("signal")
    if not args.dry_run:
        global _recipients
        _recipients = (cfg["groups"], args.config)
    write_group_list(client)

    # ── Event loop ────────────────────────────────────────────────────────────
    # Sleep interval is 15 s — short enough that we never miss a scheduled
    # time slot by more than 15 seconds, but still low-overhead.
    lists_at = time.monotonic()
    # its own client: requests.Session isn't meant to be shared between threads
    threading.Thread(target=serve_direct, name="console-direct", daemon=True,
                     args=(None if args.dry_run else build_client(cfg), threading.Event())).start()
    if not args.dry_run:
        threading.Thread(target=fill_sender_ids, name="sender-ids", daemon=True, args=(build_client(cfg),)).start()
    try:
        while True:
            schedule.run_pending()
            # Someone adding you to a group doesn't tell this loop, so look every
            # 5 minutes (one 0.6 s call to signal-cli) instead of hourly.
            if time.monotonic() - lists_at > LIST_EVERY:
                write_group_list(client)
                lists_at = time.monotonic()
            handle_control(cfg, send_fn, None if args.dry_run else client)
            message_store.purge()
            group_activity.purge()
            policy.trim_history()
            time.sleep(15)
    except KeyboardInterrupt:
        logger.info("Received KeyboardInterrupt — shutting down gracefully.")


if __name__ == "__main__":
    main()
