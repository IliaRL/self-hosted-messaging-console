"""Web Push to the console's Home Screen app: new-message alerts straight from
this server to the phone, through the browser's push service (Apple's, on an
iPhone), with no ntfy.sh in between. The payload is encrypted end to end to
the device, and still says only which app ("Xbox" / "PlayStation"), never who
or what.

data/push.json (0600) holds this server's VAPID key and the devices that
turned alerts on. watch() runs for the console's lifetime and pushes when an
automation on this machine keeps a new incoming direct message: it reads row
ids, types and directions from messages.db, never text.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid02
from py_vapid.utils import b64urlencode
from pywebpush import WebPushException, webpush

from . import hosts, paths, runner

logger = logging.getLogger(__name__)

PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "push.json")
NAMES = {"signal": "PlayStation", "telegram": "Xbox"}   # as the ntfy alerts say it
MAX_DEVICES = 10
TTL = 6 * 3600     # a phone that's offline gets it when it's back, up to 6 h later
TICK = 2.0         # seconds between looks at messages.db
# Apple wants a contact in the VAPID claim; a placeholder, so nothing about you leaves.
CLAIMS = {"sub": "mailto:webpush@example.com"}
_lock = threading.Lock()
# The browsers' push services; a subscription pointing anywhere else is refused,
# so this server only ever posts to them.
PUSH_HOSTS = ("web.push.apple.com", "fcm.googleapis.com", "push.services.mozilla.com", "notify.windows.com")


def _load() -> dict:
    try:
        with open(PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    tmp = f"{PATH}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, PATH)


def _vapid() -> Vapid02:
    with _lock:
        data = _load()
        if not data.get("vapid"):
            v = Vapid02()
            v.generate_keys()
            data["vapid"] = v.private_pem().decode("ascii")
            _save(data)
    return Vapid02.from_pem(data["vapid"].encode("ascii"))


def public_key() -> str:
    """The applicationServerKey a page subscribes with."""
    raw = _vapid().public_key.public_bytes(serialization.Encoding.X962,
                                           serialization.PublicFormat.UncompressedPoint)
    return b64urlencode(raw)


def devices() -> list[dict]:
    return [d for d in _load().get("devices", []) if isinstance(d, dict)]


def _valid(sub) -> bool:
    keys = sub.get("keys") if isinstance(sub, dict) else None
    if not isinstance(sub, dict) or not isinstance(sub.get("endpoint"), str) or len(sub["endpoint"]) > 1024:
        return False
    try:
        u = urlsplit(sub["endpoint"])
        host = (u.hostname or "").lower()
    except ValueError:
        return False
    return (u.scheme == "https" and u.port in (None, 443) and not u.username and not u.password
            and any(host == h or host.endswith("." + h) for h in PUSH_HOSTS)
            and isinstance(keys, dict) and all(isinstance(keys.get(k), str) and len(keys[k]) <= 256
                                               for k in ("p256dh", "auth")))


def add(sub: dict) -> int:
    """Turn alerts on for one device (its PushSubscription). Returns how many have them."""
    if not _valid(sub):
        raise ValueError("subscription")
    with _lock:
        data = _load()
        kept = [d for d in data.get("devices", []) if d.get("endpoint") != sub["endpoint"]]
        kept.append({"endpoint": sub["endpoint"], "keys": {k: sub["keys"][k] for k in ("p256dh", "auth")},
                     "added": time.time()})
        data["devices"] = kept[-MAX_DEVICES:]
        _save(data)
        return len(data["devices"])


def remove(endpoint: str) -> None:
    with _lock:
        data = _load()
        data["devices"] = [d for d in data.get("devices", []) if d.get("endpoint") != endpoint]
        _save(data)


def send(title: str, body: str, url: str = "/") -> int:
    """Push to every device; returns how many took it. A device whose
    subscription is gone (404/410) is forgotten. Blocking: run it off the loop."""
    targets = devices()
    if not targets:
        return 0
    vapid, ok = _vapid(), 0
    payload = json.dumps({"title": title, "body": body, "url": url})
    for d in targets:
        try:
            webpush({"endpoint": d["endpoint"], "keys": d["keys"]}, payload, vapid_private_key=vapid,
                    vapid_claims=dict(CLAIMS), ttl=TTL, timeout=15, headers={"Urgency": "high"})
            ok += 1
        except WebPushException as exc:
            code = getattr(exc.response, "status_code", None)
            if code in (404, 410):
                remove(d["endpoint"])
                logger.info("A device's push subscription has ended; removed it.")
            else:
                logger.warning("Push to a device failed: %s", code or type(exc).__name__)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Push to a device failed: %s", type(exc).__name__)
    return ok


def _newest_in(db: str, after: int) -> tuple[int, int]:
    """(highest rowid, how many incoming direct messages above *after*)."""
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            top = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM messages").fetchone()[0]
            n = conn.execute("SELECT COUNT(*) FROM messages WHERE rowid > ? AND dir = 'in'"
                             " AND type IN ('dm', 'secret')", (after,)).fetchone()[0]
            return top, n
        finally:
            conn.close()
    except sqlite3.Error:
        return after, 0


async def watch() -> None:
    """For the console's lifetime: one push per app whenever its automation on
    this machine keeps new incoming direct messages. Starts from what is
    there now, so a restart never re-alerts old ones."""
    local = [h for h in paths.HOSTS if isinstance(hosts.get_host(h), hosts.LocalHost)]
    if not local:
        return
    dbs = {p: f"{paths.repo_path(p, local[0])}/{runner.MESSAGES_DB}" for p in paths.PLATFORMS}
    loop = asyncio.get_running_loop()
    last = {p: (await loop.run_in_executor(None, _newest_in, db, 0))[0] for p, db in dbs.items()}
    while True:
        await asyncio.sleep(TICK)
        for p, db in dbs.items():
            top, n = await loop.run_in_executor(None, _newest_in, db, last[p])
            if top < last[p]:   # the file was replaced; start over from it
                last[p] = top
                continue
            last[p] = top
            if n and devices():
                loop.run_in_executor(None, send, NAMES[p], f"You got a message on {NAMES[p]}", "/#unread")
