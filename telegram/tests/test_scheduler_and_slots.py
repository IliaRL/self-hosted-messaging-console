import asyncio
import json
from datetime import date

import schedule

import main
import policy
import scheduler


def setup_function():
    schedule.clear()


def test_one_job_per_slot_trigger_including_interval_and_one_off():
    slots = [
        {"time": "09:00", "days": ["monday", "thursday"], "message": "m"},
        {"time": "12:00", "interval_days": 3, "start": "2026-12-21", "message": "m"},
        {"time": "11:00", "date": "2026-12-24", "message": "m"},
        {"time": "13:00", "days": ["friday"], "message": "m", "enabled": False},
    ]
    fired = []
    assert scheduler.register_jobs(slots, lambda i, s: fired.append(i), today=lambda: date(2026, 12, 24)) == 4
    for job in schedule.get_jobs():
        job.job_func()
    assert sorted(fired) == [0, 0, 1, 2]


def test_interval_follows_the_calendar_not_the_last_restart():
    # schedule.every(N).days counted from process start, so restarting more
    # often than every N days meant it never fired. Now: a fixed calendar.
    start = date(2026, 11, 20)
    slot = {"time": "12:00", "interval_days": 2, "start": "2026-11-20"}
    due = [d for d in range(6) if scheduler.interval_due(slot, date.fromordinal(start.toordinal() + d))]
    assert due == [0, 2, 4]
    assert not scheduler.interval_due(slot, date(2026, 11, 18))        # before its start
    # no start: anchored on the calendar itself, still every 2nd day
    bare = {"time": "12:00", "interval_days": 2}
    assert [scheduler.interval_due(bare, date.fromordinal(start.toordinal() + d)) for d in range(4)].count(True) == 2
    assert scheduler.interval_due({"interval_days": 1}, start)
    # registered daily, filtered by the calendar
    fired = []
    scheduler.register_jobs([slot], lambda i, s: fired.append(i), today=lambda: date(2026, 11, 21))
    scheduler.register_jobs([slot], lambda i, s: fired.append(i), today=lambda: date(2026, 11, 22))
    for job in schedule.get_jobs():
        assert job.unit == "days" and job.interval == 1
        job.job_func()
    assert fired == [0]


class FakeSender:
    def __init__(self):
        self.sent = []
        self.client = self

    async def send(self, recipient, message, image_path):
        self.sent.append((recipient["id"], message))

    async def send_message(self, to, text, reply_to=None):
        self.sent.append((to, text) if reply_to is None else (to, text, reply_to))

    async def send_file(self, to, path, caption=None, reply_to=None, voice_note=False):
        if isinstance(path, list):   # an album: one message each, ids in order
            self.sent.append((to, caption, [open(p, "rb").read() for p in path]))
            return [type("M", (), {"id": 500 + i})() for i in range(len(path))]
        self.sent.append((to, caption, open(path, "rb").read()) + (("voice",) if voice_note else ()))

    async def __call__(self, request):   # raw API calls (reactions)
        self.sent.append(("raw", request.peer, request.msg_id, [r.emoticon for r in request.reaction]))

    async def edit_message(self, chat, mid, text):
        self.sent.append(("edit", chat, mid, text))

    async def delete_messages(self, chat, mids, revoke=False):
        self.sent.append(("delete", chat, mids, revoke))


def _automation(cfg):
    return main.Automation(cfg, FakeSender())


def test_run_slot_paces_in_order_and_records(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)
    today = date.today().isoformat()
    cfg = {
        "pacing": {"min_seconds": 2, "max_seconds": 2},
        "recipients": [
            {"type": "dm", "id": 1, "name": "A", "enabled": True, "tags": ["family"]},
            {"type": "dm", "id": 2, "name": "B", "enabled": True, "tags": ["family"], "paused_until": today},
            {"type": "dm", "id": 3, "name": "C", "enabled": True, "tags": ["family"]},
            {"type": "dm", "id": 4, "name": "D", "enabled": True},
        ],
    }
    alerts = []
    monkeypatch.setattr(main, "run_alert", lambda outcomes: alerts.append(list(outcomes)))
    a = _automation(cfg)
    asyncio.run(a.run_slot(0, {"message": "hi", "targets": {"tags": ["family"]}}))
    assert a.sender.sent == [(1, "hi"), (3, "hi")]
    # one pacing gap between the two real sends, none for the paused one
    assert sleeps == [2.0]
    # one phone alert for the whole run, not one per chat
    assert alerts == [["sent", "skipped:paused", "sent"]]
    outcomes = [json.loads(l)["outcome"] for l in policy.HISTORY_FILE.read_text().splitlines()]
    assert outcomes == ["sent", "skipped:paused", "sent"]


def test_control_reply_and_now(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    policy.CONTROL_DIR.mkdir()
    (policy.CONTROL_DIR / "reply-1.json").write_text(json.dumps({"kind": "reply", "to": "-100", "text": "yo"}))
    (policy.CONTROL_DIR / "now-2.json").write_text(json.dumps({"kind": "now", "slot": 0, "ids": [5]}))
    cfg = {"recipients": [{"type": "group", "id": 5, "name": "G", "enabled": False}],
           "schedule": [{"message": "slot0", "image_path": None}]}
    a = _automation(cfg)

    async def go():
        await a.handle_control()
        assert a.sender.sent == [(-100, "yo")]   # the send-now runs in the background
        await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))

    asyncio.run(go())
    assert a.sender.sent == [(-100, "yo"), (5, "slot0")]
    assert not list(policy.CONTROL_DIR.iterdir())


def test_control_secret_start_and_secret_reply_are_kept_for_the_console(tmp_path, monkeypatch):
    import sqlite3
    import types

    monkeypatch.chdir(tmp_path)
    policy.CONTROL_DIR.mkdir()
    (policy.CONTROL_DIR / "secret-1.json").write_text(json.dumps({"kind": "secret", "to": "42"}))
    (policy.CONTROL_DIR / "reply-2.json").write_text(
        json.dumps({"kind": "reply", "to": "900", "type": "secret", "text": "psst"}))
    sender = FakeSender()

    async def get_entity(uid):
        return types.SimpleNamespace(first_name="Pat", last_name=None, username=None)

    async def start_secret_chat(user):
        return 900

    sender.get_entity = get_entity
    sender.secret_manager = types.SimpleNamespace(start_secret_chat=start_secret_chat)
    asyncio.run(main.Automation({"recipients": []}, sender).handle_control())

    assert sender.sent == [("900", "psst")]  # via the secret path, not send_message
    with sqlite3.connect("logs/messages.db") as c:
        rows = c.execute("SELECT chat, type, name, dir FROM messages ORDER BY ts").fetchall()
    assert rows == [("900", "secret", "Pat", "note"), ("900", "secret", "Pat", "out")]


def test_control_reply_with_a_file_sends_it_then_deletes_it(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.chdir(tmp_path)
    token = "d" * 32
    (policy.FILES_DIR / token).mkdir(parents=True)
    (policy.FILES_DIR / token / "IMG_1.jpg").write_bytes(b"jpeg")
    (policy.CONTROL_DIR / "reply-1.json").write_text(json.dumps({"kind": "reply", "to": "77", "text": "look", "file": f"{token}/IMG_1.jpg"}))
    (policy.CONTROL_DIR / "reply-2.json").write_text(json.dumps({"kind": "reply", "to": "77", "file": "bad/../x"}))
    a = _automation({"recipients": []})
    asyncio.run(a.handle_control())
    assert a.sender.sent == [(77, "look", b"jpeg")]          # the malformed one sends nothing
    assert not (policy.FILES_DIR / token).exists()
    with sqlite3.connect("logs/messages.db") as c:
        assert c.execute("SELECT text FROM messages").fetchall() == [("📎 IMG_1.jpg\nlook",)]


def test_several_files_go_as_one_album_kept_one_row_each(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.chdir(tmp_path)
    refs = []
    for i, name in enumerate(("1.jpg", "2.mp4")):
        (policy.FILES_DIR / (str(i) * 32)).mkdir(parents=True)
        (policy.FILES_DIR / (str(i) * 32) / name).write_bytes(name.encode())
        refs.append(f"{str(i) * 32}/{name}")
    (policy.CONTROL_DIR / "reply-1.json").write_text(json.dumps({"kind": "reply", "to": "77", "text": "look", "files": refs}))
    a = _automation({"recipients": []})
    asyncio.run(a.handle_control())
    assert a.sender.sent == [(77, "look", [b"1.jpg", b"2.mp4"])]
    assert not any((policy.FILES_DIR / r).exists() for r in refs)
    with sqlite3.connect("logs/messages.db") as c:
        assert c.execute("SELECT text, mid FROM messages ORDER BY rowid").fetchall() == [("📎 1.jpg\nlook", "500"), ("📎 2.mp4", "501")]


def test_a_console_recording_goes_as_a_voice_note(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for i, (t, name, voice) in enumerate((("e" * 32, "voice-1.ogg", True), ("f" * 32, "song.ogg", False), ("a" * 32, "voice-2.webm", True))):
        (policy.FILES_DIR / t).mkdir(parents=True)
        (policy.FILES_DIR / t / name).write_bytes(b"ogg")
        (policy.CONTROL_DIR / f"reply-{i}.json").write_text(json.dumps({"kind": "reply", "to": "77", "file": f"{t}/{name}", "voice": voice}))
    a = _automation({"recipients": []})
    asyncio.run(a.handle_control())
    # only an Ogg recording is a voice note; an unconverted one goes as a plain file
    assert sorted(a.sender.sent) == sorted([(77, None, b"ogg", "voice"), (77, None, b"ogg"), (77, None, b"ogg")])


def test_control_message_actions_use_the_stored_message(tmp_path, monkeypatch):
    import message_store

    monkeypatch.chdir(tmp_path)
    policy.CONTROL_DIR.mkdir()
    message_store.add(77, "dm", "Pat", "in", "lunch?", mid=10)
    message_store.add(77, "dm", "Pat", "out", "sure", mid=11)
    message_store.add(900, "secret", "Pat", "in", "psst", mid=12)
    for i, req in enumerate([
        {"kind": "reply", "to": "77", "text": "where", "quote": "10"},
        {"kind": "reply", "to": "77", "text": "gone", "quote": "999"},     # not stored: no quote
        {"kind": "react", "to": "77", "mid": "10", "emoji": "👍"},
        {"kind": "edit", "to": "77", "mid": "10", "text": "theirs"},      # not yours: ignored
        {"kind": "edit", "to": "77", "mid": "11", "text": "sure!"},
        {"kind": "delete", "to": "77", "mid": "10"},
        {"kind": "react", "to": "900", "mid": "12", "emoji": "👍"},        # secret chat: ignored
    ]):
        (policy.CONTROL_DIR / f"x-{i}.json").write_text(json.dumps(req))
    a = _automation({"recipients": []})
    asyncio.run(a.handle_control())
    assert a.sender.sent == [
        (77, "where", 10), (77, "gone"),
        ("raw", 77, 10, ["👍"]),
        ("edit", 77, 11, "sure!"),
        ("delete", 77, [10], True),
    ]
    assert message_store.get(77, 10) is None
    assert message_store.get(77, 11)["text"] == "sure!"


def test_reactions_split_into_yours_and_theirs():
    import types
    rc = lambda e, n, chosen: types.SimpleNamespace(reaction=types.SimpleNamespace(emoticon=e), count=n,
                                                    chosen_order=0 if chosen else None)
    both = types.SimpleNamespace(results=[rc("👍", 2, True)])
    split = types.SimpleNamespace(results=[rc("❤️", 1, False), rc("😂", 1, True)])
    assert main.reactions(both) == ("👍", "👍")
    assert main.reactions(split) == ("😂", "❤️")
    assert main.reactions(None) == ("", "")


def test_a_secret_chat_someone_starts_shows_in_chats_and_alerts(tmp_path, monkeypatch):
    import sqlite3
    import types

    monkeypatch.chdir(tmp_path)
    alerts = []
    monkeypatch.setattr(main, "send_ntfy_incoming", lambda: alerts.append(1) or True)
    sender = FakeSender()

    async def get_entity(uid):
        assert uid == 42
        return types.SimpleNamespace(first_name="Pat", last_name=None, username=None)

    sender.get_entity = get_entity
    a = main.Automation({"recipients": []}, sender)
    chat = types.SimpleNamespace(id=900, admin_id=42)
    asyncio.run(a._on_new_secret(chat, created_by_me=False))
    asyncio.run(a._on_new_secret(chat, created_by_me=True))  # ones you start are noted already

    with sqlite3.connect("logs/messages.db") as c:
        rows = c.execute("SELECT chat, type, name, dir FROM messages").fetchall()
    assert rows == [("900", "secret", "Pat", "note")]
    assert alerts == [1]


def test_group_messages_are_kept_for_chats(tmp_path, monkeypatch):
    import sqlite3
    import types

    monkeypatch.chdir(tmp_path)

    def event(mid, text, sender=None):
        async def get_chat():
            return types.SimpleNamespace(title="Book club")

        async def get_sender():
            return sender

        msg = types.SimpleNamespace(raw_text=text, file=None, reply_to_msg_id=None)
        return types.SimpleNamespace(chat_id=-100, id=mid, sender_id=5, message=msg,
                                     get_chat=get_chat, get_sender=get_sender)

    ola = types.SimpleNamespace(first_name="Ola", last_name=None, username=None)
    asyncio.run(main.keep_group(event(1, "hi all", ola), "in"))
    asyncio.run(main.keep_group(event(2, "hey"), "out"))
    main.message_store.remove(None, 2)   # a small group's delete names no chat

    with sqlite3.connect("logs/messages.db") as c:
        rows = c.execute("SELECT chat, type, name, sender, dir, text, mid FROM messages").fetchall()
    assert rows == [("-100", "group", "Book club", "Ola", "in", "hi all", "1")]


def test_run_alert_counts_x_of_y(monkeypatch):
    """ntfy.sh caps alerts per day; a run to many chats sends one, X of Y."""
    alerts = []
    monkeypatch.setattr(main, "_ntfy", lambda *a: alerts.append(a) or True)
    main.run_alert(["sent", "sent", "skipped:threshold", "skipped:paused"])
    assert alerts[-1][1] == "Sent to 2 of 4 chats."
    assert len(alerts[-1]) == 3                      # default priority
    main.run_alert(["skipped:threshold"] * 3)        # nothing went out: no alert
    assert len(alerts) == 1
    main.run_alert(["sent", "failed:send"])
    assert alerts[-1][1] == "Sent to 1 of 2 chats. 1 failed, details in the console."
    assert alerts[-1][3] == "high"


def test_a_refused_reply_leaves_a_note_in_the_thread(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.chdir(tmp_path)
    policy.CONTROL_DIR.mkdir()
    (policy.CONTROL_DIR / "reply-1.json").write_text(json.dumps({"kind": "reply", "to": "77", "text": "yo"}))
    a = _automation({"recipients": []})

    async def boom(*a, **k):
        raise ConnectionError("down")

    a.sender.send_message = boom
    asyncio.run(a.handle_control())
    with sqlite3.connect("logs/messages.db") as c:
        rows = c.execute("SELECT chat, dir, text FROM messages").fetchall()
    assert rows == [("77", "note", "Your reply didn't go through (ConnectionError). Send it again.")]


def test_groups_that_cant_be_posted_in_are_known_and_skipped(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    assert main.post_reason(NS(broadcast=True)) == "admins-only"
    assert main.post_reason(NS(broadcast=True, admin_rights=NS(post_messages=True))) == ""
    assert main.post_reason(NS(default_banned_rights=NS(send_messages=True))) == "admins-only"
    assert main.post_reason(NS(default_banned_rights=NS(send_messages=True), admin_rights=NS(post_messages=False))) == ""
    assert main.post_reason(NS(banned_rights=NS(send_messages=True))) == "restricted"
    assert main.post_reason(NS(left=True)) == "not-member"
    assert main.post_reason(NS(default_banned_rights=NS(send_messages=False))) == ""

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "run_alert", lambda outcomes: alerts.append(list(outcomes)))
    alerts = []
    a = _automation({"recipients": [{"type": "group", "id": 5, "name": "G", "enabled": True},
                                    {"type": "group", "id": 6, "name": "H", "enabled": True}]})
    a.unpostable = {"5": "admins-only"}
    asyncio.run(a.run_slot(0, {"message": "hi"}))
    assert a.sender.sent == [(6, "hi")]
    assert alerts == [["skipped:admins-only", "sent"]]
    # Send now from the console skips it too, rather than failing on it
    alerts.clear()
    a.sender.sent.clear()
    asyncio.run(a._send_to("now", 0, a.cfg["recipients"], "hi", []))
    assert a.sender.sent == [(6, "hi")]
    assert alerts == [["skipped:admins-only", "sent"]]


def test_sweep_keeps_unread_direct_messages_telegram_did_not_push(tmp_path, monkeypatch):
    import sqlite3
    import types
    from datetime import datetime, timezone

    import time

    from telethon.tl.types import User

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main.activity_tracker, "DB_PATH", tmp_path / "activity.db")
    main.activity_tracker.init_db()
    now = time.time()
    at = lambda ago: datetime.fromtimestamp(now - ago, timezone.utc)  # noqa: E731
    msg = lambda mid, ago, out=False: types.SimpleNamespace(  # noqa: E731
        id=mid, out=out, action=None, date=at(ago), raw_text=f"m{mid}", file=None, reply_to_msg_id=None, entities=None)
    pat = User(id=42, first_name="Pat")
    history = {42: [msg(14, 10), msg(13, 120), msg(12, 200, out=True), msg(11, 3 * 86400)]}
    dialogs = [types.SimpleNamespace(pinned=False, date=at(10), entity=pat, unread_count=3,
                                     dialog=types.SimpleNamespace(read_inbox_max_id=10)),
               types.SimpleNamespace(pinned=False, date=at(5 * 86400), entity=User(id=43, first_name="Old"),
                                     unread_count=1, dialog=types.SimpleNamespace(read_inbox_max_id=0))]
    history[43] = [msg(5, 5 * 86400)]

    sender = FakeSender()

    async def iter_dialogs():
        for d in dialogs:
            yield d

    async def iter_messages(entity, min_id, limit):
        for m in history[entity.id]:
            if m.id > min_id:
                yield m

    sender.iter_dialogs, sender.iter_messages = iter_dialogs, iter_messages
    a = main.Automation({"recipients": []}, sender)
    main.message_store.add(42, "dm", "Pat", "in", "m13", mid=13)   # the listener had this one

    # the periodic check: the last day only, not the last minute (the listener's)
    assert asyncio.run(a.sweep(since=now - 86400)) == 0
    history[42][0].date = at(90)
    assert asyncio.run(a.sweep(since=now - 86400)) == 1
    # "Check Telegram": everything still unread, at the time it was sent
    assert asyncio.run(a.sweep()) == 2
    with sqlite3.connect("logs/messages.db") as c:
        assert sorted(c.execute("SELECT chat, mid, dir FROM messages").fetchall()) == [
            ("42", "11", "in"), ("42", "13", "in"), ("42", "14", "in"), ("43", "5", "in")]
    # opened in the console: not found again once the day has wiped it
    main.message_store.seen({"42": now})
    with sqlite3.connect("logs/messages.db") as c:
        c.execute("DELETE FROM messages WHERE chat = '42'")
    assert asyncio.run(a.sweep()) == 0


def test_a_direct_message_alerts_even_if_saving_it_fails(tmp_path, monkeypatch):
    import types

    monkeypatch.chdir(tmp_path)
    alerts = []
    monkeypatch.setattr(main, "send_ntfy_incoming", lambda: alerts.append(1) or True)
    monkeypatch.setattr(main.activity_tracker, "record_dm_sender", lambda *a: 1 / 0)
    sender = FakeSender()
    handlers = []
    sender.on = lambda ev: (lambda f: handlers.append(f) or f)
    sender.secret_manager = None
    a = main.Automation({"recipients": []}, sender)
    a.register_listeners()

    async def get_sender():
        return None

    ev = types.SimpleNamespace(is_group=False, is_channel=False, is_private=True, chat_id=42, id=1,
                               get_sender=get_sender, message=types.SimpleNamespace(raw_text="x", file=None))
    asyncio.run(handlers[0](ev))
    assert alerts == [1]
