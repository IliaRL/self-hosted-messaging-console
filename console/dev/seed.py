"""Build synthetic automation repos for driving the console without real data.

    uv run python dev/seed.py /tmp/console-demo
    CONSOLE_FAKE_ROOT=/tmp/console-demo ./run.sh --port 8766

Every name, id and message below is invented. Re-running wipes and rebuilds.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import shutil
import sqlite3
import sys
import time
import wave
from pathlib import Path

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360f8cfc0000003010100c9fe92ef0000000049454e44ae426082"
)

FIRST = ["Ada", "Bo", "Cleo", "Dev", "Eli", "Fay", "Gus", "Hana", "Ivo", "Juno",
         "Kai", "Lena", "Milo", "Nia", "Oren", "Pia", "Quin", "Rhea", "Sol", "Tove"]
GROUPS = ["Book club", "Climbing crew", "Neighbours", "Choir altos", "Band practice",
          "Allotment", "Running club", "Board games", "Film night", "Parents' room"]

MESSAGE = "## Message\nDemo message for the synthetic console.\nSecond line.\n\n## Image\nIMG's/sample.png\n"


def signal_config() -> dict:
    return {
        "api": {"base_url": "http://127.0.0.1:9", "timeout_seconds": 30},
        "min_messages_threshold": 8,
        "account": {"phone_number": "${SIGNAL_PHONE_NUMBER}"},
        "groups": [
            {"id": f"group.DEMO{i:02d}", "name": g, "enabled": i % 4 != 3,
             **({"tags": ["core"]} if i < 4 else {})}
            for i, g in enumerate(GROUPS[:8])
        ],
        "schedule": [
            {"time": t, "days": d, "message": "x", "image_path": None, "enabled": True}
            for t, d in [("09:00", ["monday", "thursday"]), ("13:30", ["saturday"]),
                         ("19:00", ["tuesday", "friday"])]
        ],
        "logging": {"level": "INFO", "log_file": "logs/signal_automation.log",
                    "max_bytes": 1000000, "backup_count": 3},
    }


def telegram_config() -> dict:
    rng = random.Random(7)
    recipients = []
    for i in range(36):
        kind = "group" if i % 6 == 0 else ("secret" if i % 7 == 0 else "dm")
        name = GROUPS[i % len(GROUPS)] if kind == "group" else f"{FIRST[i % 20]} {chr(65 + i % 26)}."
        rid = -(1000000 + i) if kind == "group" else 5000 + i
        recipients.append({"type": kind, "id": rid, "name": name,
                           "enabled": rng.random() > 0.2,
                           **({"user_id": 9000 + i} if kind == "secret" else {})})
    return {
        "account": {"api_id": "${TELEGRAM_API_ID}", "api_hash": "${TELEGRAM_API_HASH}",
                    "session": "logs/telegram.session"},
        "secret": {"db_path": "logs/secret_chats.db", "auto_accept": True, "ttl_seconds": 0},
        "min_messages_threshold": 5,
        "recipients": recipients,
        "schedule": [
            {"time": "12:00", "interval_days": 2, "message": "x", "image_path": None, "enabled": True},
            {"time": "20:15", "days": ["sunday"], "message": "x", "image_path": None, "enabled": False},
        ],
        "logging": {"level": "INFO", "log_file": "logs/telegram_automation.log",
                    "max_bytes": 1000000, "backup_count": 3},
    }


def activity_db(path: Path, col: str, ids: list) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(f"""
        CREATE TABLE group_messages (id INTEGER PRIMARY KEY, {col} TEXT, received_at TEXT);
        CREATE TABLE last_send ({col} TEXT PRIMARY KEY, sent_at TEXT);
        CREATE TABLE IF NOT EXISTS dm_senders (number TEXT PRIMARY KEY, name TEXT, last_seen TEXT);
    """)
    for n, rid in enumerate(ids):
        if n == 0:
            continue  # first group: no send history
        conn.execute(f"INSERT INTO last_send VALUES (?, datetime('now', '-2 days'))", (str(rid),))
        for _ in range((n * 3) % 13):
            conn.execute(f"INSERT INTO group_messages ({col}, received_at) "
                         "VALUES (?, datetime('now', '-1 day'))", (str(rid),))
    conn.execute("INSERT OR IGNORE INTO dm_senders VALUES ('+10000000001', 'Demo Person', datetime('now'))")
    conn.commit()
    conn.close()


def messages_db(path: Path, platform: str) -> None:
    """Synthetic direct messages from the last few hours (same schema as the
    automations' message_store)."""
    now = time.time()
    # (chat, type, name, dir, text, seconds ago, mid, quote, react_me, react_them, edited)
    rows = {
        "signal": [("+10000000001", "dm", "Demo Person", "in", "Are we still on for Friday?", 7200, 1, None, "👍", "", 0),
                   ("+10000000001", "dm", "", "out", "Yes, 7pm works.", 7000, 2, 1, "", "❤️", 0),
                   ("+10000000001", "dm", "", "out", "I'll bring the board games.", 6900, 3, None, "", "", 1),
                   ("+10000000001", "dm", "Demo Person", "in", "📎 Photo", 6000, 5, None, "", "", 0),
                   ("+10000000001", "dm", "Demo Person", "in", "📎 Voice message", 5900, 6, None, "", "", 0),
                   ("+10000000002", "dm", "Sam Example", "in", "Thanks for the invite!", 600, 4, None, "", "", 0)],
        "telegram": [("5003", "dm", "Dev D.", "in", "📎 Photo\nGot the photos, thanks", 90000 - 3600 * 23, 101, None, "", "", 0),
                     ("5003", "dm", "Dev D.", "in", "The second one is my favourite", 5400, 102, None, "🔥", "", 0),
                     ("5003", "dm", "Dev D.", "out", "Any time", 5300, 103, 102, "", "👍", 0),
                     ("5003", "dm", "Dev D.", "out", "Sending the rest tonight", 5200, 104, None, "", "", 1),
                     ("900001", "secret", "Ola N.", "note", "Secret chat requested. It works once they accept it in Telegram.", 3600, None, None, "", "", 0),
                     ("900001", "secret", "Ola N.", "in", "Accepted. Hi!", 300, None, None, "", "", 0)],
    }[platform]
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE messages (ts REAL NOT NULL, chat TEXT NOT NULL, type TEXT NOT NULL,"
                 " name TEXT NOT NULL DEFAULT '', dir TEXT NOT NULL, text TEXT NOT NULL, mid TEXT,"
                 " quote TEXT, react_me TEXT, react_them TEXT, edited INTEGER NOT NULL DEFAULT 0, file TEXT, sender TEXT,"
                 " delivered_at REAL, read_at REAL, sender_id TEXT)")
    # Photos (message_store.keep_file layout): the console's own icon stands in.
    files = {}
    for mid in (5, 101):
        ref = f"{mid:032x}/photo.png"
        (path.parent / "media" / ref).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path(__file__).parent.parent / "static" / "icon.png", path.parent / "media" / ref)
        files[mid] = ref
    if platform == "signal":   # a voice note: one second of a 440 Hz tone
        ref = f"{6:032x}/voice.wav"
        (path.parent / "media" / ref).parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(path.parent / "media" / ref), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
            w.writeframes(b"".join(int(8000 * math.sin(2 * math.pi * 440 * i / 8000)).to_bytes(2, "little", signed=True)
                                   for i in range(8000)))
        files[6] = ref
    conn.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL)",
                     [(now - ago, chat, t, name, d, text, mid, quote, me, them, ed, files.get(mid))
                      for chat, t, name, d, text, ago, mid, quote, me, them, ed in rows])
    # Read, then delivered, on Signal; read, then not yet, on Telegram.
    for mid, delivered, read in ((2, 6950, 6500), (3, 6850, None), (103, None, 5100)):
        conn.execute("UPDATE messages SET delivered_at = ?, read_at = ? WHERE mid = ?",
                     (delivered and now - delivered, read and now - read, str(mid)))
    # A group (listed in chats.json below): several people, your scheduled send, a reply.
    gid = "group.NEW0" if platform == "signal" else "7001"
    gname = "Quiz team" if platform == "signal" else "Hiking club"
    invite = "https://signal.group/#CjQKIDemoInvite" if platform == "signal" else "https://t.me/+DemoInvite"
    conn.executemany("INSERT INTO messages (ts, chat, type, name, dir, text, mid, quote, react_them, sender)"
                     " VALUES (?, ?, 'group', ?, ?, ?, ?, ?, ?, ?)", [
        (now - 5000, gid, gname, "out", "📎 poster.jpg\nThis week's message", 301, None, "", None),
        (now - 4000, gid, gname, "in", "Who's coming on Saturday?", 302, None, "", "Aino L."),
        (now - 3900, gid, gname, "in", "Count me in", 303, 302, "👍", "Benny S."),
        (now - 3800, gid, gname, "in", "Same, bringing snacks", 304, None, "", "Benny S."),
        (now - 1200, gid, gname, "in", "Great, see you all there", 305, None, "", "Aino L."),
        (now - 1100, gid, gname, "in", f"Join the walks group too: {invite}", 306, None, "", "Benny S."),
        (now - 1000, gid, gname, "in", "The route is on https://example.com/route, parking at www.example.org/parking.", 307, None, "", "Aino L."),
        (now - 900, gid, gname, "out", f"Thanks, {invite}", 308, None, "", None),
    ])
    ids = {"Aino L.": "+10000000002", "Benny S.": "+10000000003"} if platform == "signal" else {"Aino L.": "5102", "Benny S.": "5103"}
    conn.executemany("UPDATE messages SET sender_id = ? WHERE sender = ?", [(i, n) for n, i in ids.items()])
    conn.commit()
    conn.close()


def log_lines(platform: str) -> str:
    return "\n".join([
        f"2026-10-12 09:00:01 INFO {platform}: scheduled send starting",
        f"2026-10-12 09:00:03 INFO {platform}: sent to Book club",
        f"2026-10-12 09:00:04 WARNING {platform}: skipped Neighbours (3 messages, threshold 8)",
        f"2026-10-12 09:00:06 ERROR {platform}: send to Film night failed: timeout",
        f"2026-10-12 09:00:07 INFO {platform}: run complete",
    ]) + "\n"


def solid_png(r: int, g: int, b: int, size: int = 64) -> bytes:
    """A one-colour PNG, so the demo's photo picker has something to show."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + bytes((r, g, b)) * size for _ in range(size))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def build(root: Path) -> None:
    shutil.rmtree(root, ignore_errors=True)
    for host in ("local",):
        for platform, cfg in (("signal", signal_config()), ("telegram", telegram_config())):
            repo = root / host / platform
            (repo / "logs").mkdir(parents=True)
            (repo / "IMG's").mkdir()
            (repo / "IMG's" / "sample.png").write_bytes(PNG)
            for name, rgb in (("sunrise.png", (240, 140, 60)), ("harbour.png", (40, 110, 200)),
                              ("meadow.png", (70, 160, 90))):
                (repo / "IMG's" / name).write_bytes(solid_png(*rgb))
            (repo / "config.json").write_text(json.dumps(cfg, indent=2) + "\n")
            (repo / "MESSAGE.md").write_text(MESSAGE)
            (repo / "logs" / f"{platform}_automation.log").write_text(log_lines(platform))
            if platform == "signal":
                (repo / "group_activity.py").write_text("def _normalize(g):\n    return g\n")
                activity_db(repo / "logs" / "group_activity.db", "group_id",
                            [g["id"] for g in cfg["groups"]])
            else:
                (repo / "activity_tracker.py").write_text("def _key(c):\n    return str(int(c))\n")
                activity_db(repo / "logs" / "activity.db", "chat_id",
                            [r["id"] for r in cfg["recipients"] if r["type"] == "group"])
            # The demo server runs the updated automation, so every feature shows.
            (repo / ".running").touch()
            (repo / "logs" / "runner.json").write_text(json.dumps({
                "platform": platform, "version": 2, "started_at": "2026-10-14T08:00:00",
                "features": ["targets", "variants", "one_off", "paused_until", "bypass_threshold",
                             "pacing", "blackout_dates", "control", "history", "chats",
                             "conversations", "chat_files", "chat_actions", "group_chats", "read_receipts",
                             "group_join", "link_preview", "multi_media", "unread_keep", "chat_albums", "find_people", "captcha"]
                             + (["unread_check", "interval_start"] if platform == "telegram" else [])}))
            if platform == "signal":  # the message listener, connected an hour ago
                (repo / "logs" / "health.json").write_text(json.dumps(
                    {"listener": {"up": True, "since": time.time() - 3600, "heard": time.time() - 120}}))
            messages_db(repo / "logs" / "messages.db", platform)
            ids = [(g["id"], g["name"]) for g in cfg.get("groups", cfg.get("recipients", []))]
            outcomes = ["sent", "sent", "skipped:threshold", "sent", "failed:api", "skipped:paused"]
            (repo / "logs" / "sends.jsonl").write_text("".join(
                json.dumps({"at": f"2026-10-{12 + n % 2}T09:00:{n % 60:02d}", "slot": n % 2,
                            "id": rid, "name": name, "outcome": outcomes[n % len(outcomes)]}) + "\n"
                for n, (rid, name) in enumerate(ids[:14])))
            extra = [{"id": f"group.NEW{i}" if platform == "signal" else 7000 + i,
                      "name": n, "type": "group" if platform == "signal" or i % 2 else "dm",
                      "members": 996 if i == 0 else 1 if i == 3 else 12}
                     for i, n in enumerate(["Quiz team", "Hiking club", "Ola N.", "Pat K."])]
            if platform == "signal":  # the invite posted in Quiz team is Quiz team's own
                extra[0]["invite"] = hashlib.sha256(b"CjQKIDemoInvite").hexdigest()
            if platform == "telegram":  # a channel: not a group, so Chats leaves it out
                extra.append({"id": 7100, "name": "News channel", "type": "group", "broadcast": True})
            # People for the New chat picker (synthetic names and numbers).
            people = ["Aino L.", "Benny S.", "Carla M.", "Dev D.", "Eero K.", "Fatima R.", "Gus T.",
                      "Hanna V.", "Iris P.", "Jon B.", "Kalle N.", "Lumi H.", "Mika J.", "Noor A."]
            extra += [{"id": f"+1000000{i:04d}" if platform == "signal" else 8000 + i, "name": n,
                       "type": "dm", "sub": f"+1000000{i:04d}" if platform == "signal" else f"@{n.split()[0].lower()}"}
                      for i, n in enumerate(people)]
            (repo / "logs" / "chats.json").write_text(json.dumps({
                "updated_at": "2026-10-14T08:01:00",
                "chats": [{"id": rid, "name": name, "type": "group"} for rid, name in ids[:3]] + extra}))
            # someone New chat found by username: "demo_friend" (Telegram) / "demo.01" (Signal)
            (repo / "logs" / "lookups.json").write_text(json.dumps({
                "demo_friend" if platform == "telegram" else "demo.01":
                    {"found": True, "id": "7007" if platform == "telegram" else "+15550007007",
                     "name": "Demo Friend", "at": time.time()}}))
            if platform == "telegram":  # what the automation found the posted invite leads to
                (repo / "logs" / "link_previews.json").write_text(json.dumps({"invite:DemoInvite": {
                    "found": True, "name": "Weekend walkers", "kind": "group", "members": 1234,
                    "member": False, "approval": True, "at": time.time()}}))
                conn = sqlite3.connect(repo / "logs" / "activity.db")
                conn.execute("INSERT OR IGNORE INTO dm_senders VALUES ('5003', 'Dev D.', datetime('now'))")
                conn.commit()
                conn.close()


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/console-demo")
    build(target)
    print(f"seeded {target}")
