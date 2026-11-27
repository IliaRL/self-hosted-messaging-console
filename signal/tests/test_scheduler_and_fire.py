import json
import os
import json
from pathlib import Path
from datetime import date

import pytest
import schedule

import main
import policy
import scheduler
from signal_client import SignalAPIError, SignalClient


def setup_function():
    schedule.clear()


def test_one_job_per_slot_trigger_not_per_recipient():
    slots = [
        {"time": "09:00", "days": ["monday", "thursday"], "message": "m", "enabled": True},
        {"time": "10:00", "days": ["friday"], "message": "m", "enabled": False},
        {"time": "11:00", "date": "2026-12-24", "message": "m", "enabled": True},
    ]
    fired = []
    assert scheduler.register_jobs(slots, lambda i, s: fired.append(i)) == 3
    for job in schedule.get_jobs():
        job.job_func()
    assert sorted(fired) == [0, 0, 2]


def test_fire_respects_targets_pause_blackout_and_records(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    today = date.today().isoformat()
    groups = [
        {"id": "g1", "name": "One", "enabled": True, "tags": ["core"]},
        {"id": "g2", "name": "Two", "enabled": True, "tags": ["core"], "paused_until": today},
        {"id": "g3", "name": "Three", "enabled": True},
    ]
    sent = []

    def send(gid, message, image, bypass_threshold=False):
        sent.append((gid, bypass_threshold))
        return "sent"

    slot = {"time": "09:00", "message": "m", "targets": {"tags": ["core"]}}
    main.make_fire_fn({}, send, groups)(0, slot)
    assert sent == [("g1", False)]
    outcomes = policy.HISTORY_FILE.read_text()
    assert '"skipped:paused"' in outcomes and '"g3"' not in outcomes

    sent.clear()
    main.make_fire_fn({"blackout_dates": [today]}, send, groups)(0, {"time": "09:00", "message": "m"})
    assert sent == []


def test_console_now_and_test_requests(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    policy.CONTROL_DIR.mkdir()
    (policy.CONTROL_DIR / "now-1.json").write_text('{"kind": "now", "slot": 1}')
    (policy.CONTROL_DIR / "test-2.json").write_text('{"kind": "test", "ids": ["g3"]}')
    (policy.CONTROL_DIR / "now-3.json").write_text('{"kind": "now", "slot": 9}')
    cfg = {
        "groups": [{"id": "g1", "enabled": True}, {"id": "g3", "enabled": False}],
        "schedule": [{"message": "first"}, {"message": "second", "image_path": None}],
    }
    calls = []
    main.handle_control(cfg, lambda gid, msg, img, bypass_threshold=False:
                        calls.append((gid, msg, bypass_threshold)) or "sent")
    assert calls == [("g1", "second", True), ("g3", main.TEST_MESSAGE, True)]


def test_console_reply_and_disappearing_timer(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.chdir(tmp_path)
    policy.CONTROL_DIR.mkdir()
    (policy.CONTROL_DIR / "reply-1.json").write_text('{"kind": "reply", "to": "+1555", "text": "hey"}')
    (policy.CONTROL_DIR / "expire-2.json").write_text('{"kind": "expire", "to": "+1555", "seconds": 86400}')
    (policy.CONTROL_DIR / "expire-3.json").write_text('{"kind": "expire", "to": "+1555", "seconds": "x"}')

    class Client:
        calls = []

        def send_message(self, to, text, image_path=None, **_):
            self.calls.append(("send", to, text))
            return {"timestamp": "123"}

        def set_expiration(self, to, name, seconds):
            self.calls.append(("expire", to, seconds))

    client = Client()
    main.handle_control({}, None, client)
    assert client.calls == [("send", "+1555", "hey"), ("expire", "+1555", 86400)]
    with sqlite3.connect("logs/messages.db") as c:
        rows = c.execute("SELECT chat, dir, text FROM messages ORDER BY ts").fetchall()
    assert rows == [("+1555", "out", "hey"), ("+1555", "note", "Disappearing messages set to 1 day.")]


def test_console_reply_with_a_file_sends_it_then_deletes_it(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.chdir(tmp_path)
    token = "c" * 32
    (policy.FILES_DIR / token).mkdir(parents=True)
    (policy.FILES_DIR / token / "a.pdf").write_bytes(b"%PDF")
    (policy.CONTROL_DIR / "reply-1.json").write_text(f'{{"kind": "reply", "to": "+1555", "file": "{token}/a.pdf"}}')

    class Client:
        calls = []

        def send_message(self, to, text, image_path=None, **_):
            self.calls.append((to, text, [Path(p).read_bytes() for p in image_path]))
            Client.n = getattr(Client, "n", 8) + 1
            return {"timestamp": str(Client.n)}

    client = Client()
    main.handle_control({}, None, client)
    assert client.calls == [("+1555", "", [b"%PDF"])]
    assert not (policy.FILES_DIR / token).exists()
    with sqlite3.connect("logs/messages.db") as c:
        assert c.execute("SELECT text FROM messages").fetchall() == [("📎 a.pdf",)]

    # chat_albums: several files in one message, one row each, the text and mid with the first
    refs = []
    for i, name in enumerate(("1.jpg", "2.mp4", "3.jpg")):
        (policy.FILES_DIR / (str(i) * 32)).mkdir(parents=True)
        (policy.FILES_DIR / (str(i) * 32) / name).write_bytes(name.encode())
        refs.append(f"{str(i) * 32}/{name}")
    (policy.CONTROL_DIR / "reply-2.json").write_text(json.dumps({"kind": "reply", "to": "+1555", "text": "hi",
                                                                 "files": refs + ["bad/../x"]}))
    client.calls.clear()
    main.handle_control({}, None, client)
    assert client.calls == [("+1555", "hi", [b"1.jpg", b"2.mp4", b"3.jpg"])]
    assert not any((policy.FILES_DIR / r).exists() for r in refs)
    with sqlite3.connect("logs/messages.db") as c:
        assert c.execute("SELECT text, mid, file IS NOT NULL FROM messages ORDER BY rowid").fetchall()[1:] == [
            ("📎 1.jpg\nhi", "10", 1), ("📎 2.mp4", None, 1), ("📎 3.jpg", None, 1)]


def test_console_join_reports_each_outcome_in_the_thread_and_never_the_link(tmp_path, monkeypatch, caplog):
    import sqlite3

    monkeypatch.chdir(tmp_path)
    policy.CONTROL_DIR.mkdir()
    link = "https://signal.group/#CjQKIabc"
    for i, url in enumerate([link, link, link, "https://evil.example/#CjQKIabc", "https://signal.group/#a b"]):
        (policy.CONTROL_DIR / f"join-{i}.json").write_text(json.dumps({"kind": "join", "to": "group.x", "url": url}))
    outcomes = [{"groupId": "g", "results": []}, {"groupId": "g", "onlyRequested": True}, SignalAPIError("refused")]
    listed = []
    monkeypatch.setattr(main, "write_group_list", listed.append)

    class Client:
        calls = []

        def join_group(self, url):
            self.calls.append(url)
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    client = Client()
    main.handle_control({}, None, client)
    assert client.calls == [link, link, link]  # the two bad links never reach Signal
    assert listed == [client, client]          # the list refreshes only when something changed
    with sqlite3.connect("logs/messages.db") as c:
        rows = c.execute("SELECT chat, type, dir, text FROM messages ORDER BY rowid").fetchall()
    assert [r[:3] for r in rows] == [("group.x", "group", "note")] * 3
    assert [r[3].split(".")[0] for r in rows] == ["Joined that group", "Asked to join that group", "Couldn't join that group"]
    assert link not in caplog.text


def test_join_group_asks_the_daemon_over_its_socket(monkeypatch):
    import socketserver
    import threading

    import signal_client

    got = []
    answers = [b'{"id":"x","method":"receive"}\n{"jsonrpc":"2.0","result":{"groupId":"g","onlyRequested":true},"id":1}\n',
               b'{"jsonrpc":"2.0","error":{"code":-1,"message":"Group link is invalid"},"id":1}\n', b""]

    class Daemon(socketserver.StreamRequestHandler):
        def handle(self):
            got.append(self.rfile.readline())
            self.wfile.write(answers.pop(0))

    server = socketserver.TCPServer(("127.0.0.1", 0), Daemon)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(signal_client, "DAEMON", server.server_address)
    try:
        client = SignalClient("http://x", "+1555")
        link = "https://signal.group/#abc"
        assert client.join_group(link) == {"groupId": "g", "onlyRequested": True}
        assert json.loads(got[0])["params"] == {"account": "+1555", "uri": link}
        for _ in range(2):  # refused by Signal; no answer at all
            with pytest.raises(SignalAPIError):
                client.join_group(link)
    finally:
        server.shutdown()
        server.server_close()


def test_receive_monitor_keeps_phone_sent_dms_but_not_groups(monkeypatch):
    import receive_monitor as rm

    monkeypatch.setattr(rm, "PHONE_NUMBER", "+1000")
    sync = lambda **sent: {"syncMessage": {"sentMessage": {"message": "m", "timestamp": 5, **sent}}}
    assert rm.sent_from_phone(sync(destinationNumber="+1555")) == ("+1555", "m", 5, None)
    assert rm.sent_from_phone(sync(destinationNumber="+1000")) is None        # Note to Self
    assert rm.sent_from_phone(sync(groupInfo={"groupId": "g"})) is None
    assert rm.sent_from_phone({"dataMessage": {"message": "m"}}) is None


def test_console_message_actions_use_the_stored_message(tmp_path, monkeypatch):
    import message_store

    monkeypatch.chdir(tmp_path)
    policy.CONTROL_DIR.mkdir()
    message_store.add("+1555", "dm", "Pat", "in", "lunch?", mid=100)
    message_store.add("+1555", "dm", "Pat", "out", "sure", mid=200)
    for i, req in enumerate([
        '{"kind": "reply", "to": "+1555", "text": "where", "quote": "100"}',
        '{"kind": "react", "to": "+1555", "mid": "100", "emoji": "👍"}',
        '{"kind": "react", "to": "+1555", "mid": "100", "emoji": ""}',
        '{"kind": "edit", "to": "+1555", "mid": "200", "text": "sure!"}',
        '{"kind": "edit", "to": "+1555", "mid": "100", "text": "not mine"}',
        '{"kind": "delete", "to": "+1555", "mid": "200"}',
        '{"kind": "delete", "to": "+1555", "mid": "999"}',
    ]):
        (policy.CONTROL_DIR / f"x-{i}.json").write_text(req)

    class Client:
        phone_number = "+1000"
        calls = []

        def send_message(self, to, text, image_path=None, quote=None, edit_timestamp=None):
            self.calls.append(("send", text, quote, edit_timestamp))
            return {"timestamp": 300}

        def react(self, to, author, ts, emoji, remove=False):
            self.calls.append(("react", author, ts, emoji, remove))

        def remote_delete(self, to, ts):
            self.calls.append(("delete", ts))

    client = Client()
    main.handle_control({}, None, client)
    assert client.calls == [
        ("send", "where", {"timestamp": "100", "author": "+1555", "message": "lunch?"}, None),
        ("react", "+1555", 100, "👍", False),
        ("react", "+1555", 100, "👍", True),
        ("send", "sure!", None, 200),
        ("delete", 200),
    ]
    assert message_store.get("+1555", 200) is None
    assert message_store.get("+1555", 300)["quote"] == "100"
    assert message_store.get("+1555", 100)["react_me"] == ""


def test_receive_monitor_applies_reactions_edits_and_deletes(tmp_path, monkeypatch):
    import message_store
    import receive_monitor as rm

    monkeypatch.chdir(tmp_path)
    message_store.add("+1555", "dm", "Pat", "in", "hi", mid=1)
    message_store.add("+1555", "dm", "Pat", "out", "yo", mid=2)
    theirs = lambda data: {"sourceNumber": "+1555", "dataMessage": data}
    assert rm.apply_changes(theirs({"reaction": {"emoji": "❤️", "targetSentTimestamp": 2}}))
    assert rm.apply_changes({"syncMessage": {"sentMessage": {"destinationNumber": "+1555",
                             "reaction": {"emoji": "😂", "targetSentTimestamp": 1}}}})
    assert rm.apply_changes({"sourceNumber": "+1555", "editMessage": {
        "targetSentTimestamp": 1, "dataMessage": {"message": "hi!"}}})
    assert not rm.apply_changes(theirs({"message": "plain"}))
    assert rm.apply_changes(theirs({"groupInfo": {"groupId": "g"}, "reaction": {"emoji": "x"}}))  # groups too
    row = message_store.get("+1555", 1)
    assert (row["text"], row["edited"], row["react_me"]) == ("hi!", 1, "😂")
    assert message_store.get("+1555", 2)["react_them"] == "❤️"
    assert rm.apply_changes(theirs({"remoteDelete": {"timestamp": 1}}))
    assert message_store.get("+1555", 1)["text"] == message_store.DELETED   # they deleted it: a placeholder


def test_update_message_stamps_variants(tmp_path):
    import json
    import update_message as um
    md = tmp_path / "MESSAGE.md"
    md.write_text("## Message\nDefault\n\n## Image\n\n## Message: weekend\nSat text\n\n## Image: weekend\nIMG's/w.png\n")
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"schedule": [{"time": "09:00"}, {"time": "10:00", "variant": "weekend"}]}))
    assert um.parse_message_file(md) == ("Default", None)
    variants = um.parse_variants(md)
    assert variants == {"weekend": ("Sat text", "IMG's/w.png")}
    um.apply_to_config("Default", None, cfg, variants)
    slots = json.loads(cfg.read_text())["schedule"]
    assert [(s["message"], s["image_path"]) for s in slots] == [("Default", None), ("Sat text", "IMG's/w.png")]


def test_chat_replies_go_out_during_a_paced_send(tmp_path, monkeypatch):
    # A paced send to many groups takes minutes; a reply must not wait for it.
    monkeypatch.chdir(tmp_path)
    policy.CONTROL_DIR.mkdir()
    monkeypatch.setattr(policy, "pacing_delay", lambda cfg: 12)
    clock = [0.0]
    monkeypatch.setattr(main.time, "monotonic", lambda: clock[0])
    sent = []

    def sleep(s):
        clock[0] += s
        if clock[0] == 5:   # the console drops a reply and a send-now mid-wait
            (policy.CONTROL_DIR / "reply-1.json").write_text('{"kind": "reply", "to": "+1555", "text": "hey"}')
            (policy.CONTROL_DIR / "now-2.json").write_text('{"kind": "now", "slot": 0}')
    monkeypatch.setattr(main.time, "sleep", sleep)

    class Client:
        def send_message(self, to, text, image_path=None, **_):
            sent.append(("reply", to, clock[0]))
            return {"timestamp": "1"}

    groups = [{"id": "g1", "enabled": True}, {"id": "g2", "enabled": True}]
    main.make_fire_fn({}, lambda gid, *a, **k: sent.append(("group", gid, clock[0])) or "sent",
                      groups, Client())(0, {"time": "09:00", "message": "m"})
    assert sent == [("group", "g1", 0.0), ("reply", "+1555", 5.0), ("group", "g2", 12.0)]
    assert (policy.CONTROL_DIR / "now-2.json").exists()   # sends to groups wait for the main loop


def test_replies_have_their_own_thread_while_a_group_send_blocks(tmp_path, monkeypatch):
    # One big group can take over a minute in signal-cli; a reply waited behind it.
    import threading

    monkeypatch.chdir(tmp_path)
    policy.CONTROL_DIR.mkdir()
    done, stop = threading.Event(), threading.Event()

    class Client:
        def send_message(self, to, text, image_path=None, **_):
            done.set()
            return {"timestamp": "1"}

    worker = threading.Thread(target=main.serve_direct, args=(Client(), stop, 0.01), daemon=True)
    worker.start()
    (policy.CONTROL_DIR / "now-1.json").write_text('{"kind": "now", "slot": 0}')
    (policy.CONTROL_DIR / "reply-2.json").write_text('{"kind": "reply", "to": "+1555", "text": "hey"}')
    assert done.wait(5)            # sent with the main loop busy elsewhere
    stop.set()
    worker.join(5)
    assert os.listdir(policy.CONTROL_DIR) == ["now-1.json"]   # group sends stay for the main loop


def test_group_messages_are_kept_for_chats_without_an_alert(tmp_path, monkeypatch):
    import base64
    import sqlite3

    import group_activity
    import message_store
    import receive_monitor as rm

    monkeypatch.chdir(tmp_path)
    inner = base64.b64encode(b"sixteen-byte-id!").decode()          # the WebSocket's form
    rest = "group." + base64.b64encode(inner.encode()).decode()      # chats.json / config form
    g = {"groupId": inner, "groupName": "Book club", "type": "DELIVER"}
    # One encoding everywhere: the activity counter already reduces both to the same key.
    assert rm.group_chat({"groupInfo": g}) == rest
    assert group_activity._normalize(rest) == group_activity._normalize("group." + inner)

    theirs = {"timestamp": 7, "sourceName": "Ola", "sourceNumber": "+1555",
              "dataMessage": {"message": "hi all", "groupInfo": g}}
    mine = {"syncMessage": {"sentMessage": {"message": "hey", "timestamp": 8, "groupInfo": g}}}
    update = {"timestamp": 9, "dataMessage": {"groupInfo": g}}       # someone joined: no text
    assert all(rm.keep_group(e) for e in (theirs, mine, update))
    assert not rm.keep_group({"timestamp": 1, "dataMessage": {"message": "dm"}})
    assert rm.apply_changes({"sourceNumber": "+1555", "dataMessage": {
        "groupInfo": g, "reaction": {"emoji": "🔥", "targetSentTimestamp": 8}}})

    # Your scheduled send shows in the group's thread too.
    class Client:
        def send_message(self, gid, message, image_path=None):
            return {"timestamp": 10}

    (tmp_path / "img.jpg").write_bytes(b"x")
    assert main.make_send_fn(Client(), [])(rest, "weekly", str(tmp_path / "img.jpg")) == "sent"

    with sqlite3.connect(message_store.DB_PATH) as c:
        rows = c.execute("SELECT chat, type, name, sender, dir, text, mid, react_them FROM messages ORDER BY ts").fetchall()
    assert rows == [
        (rest, "group", "Book club", "Ola", "in", "hi all", "7", None),
        (rest, "group", "Book club", None, "out", "hey", "8", "🔥"),
        (rest, "group", "", None, "out", "📎 img.jpg\nweekly", "10", None),
    ]


class _Lister:
    phone_number = "+1555"

    def __init__(self, groups):
        self.groups = groups

    def list_groups(self):
        return self.groups

    def list_contacts(self):
        return []


def _member(gid, name="A group"):
    return {"id": gid, "name": name, "members": ["+1555", "uuid-1", "uuid-2"], "blocked": False}


def test_a_newly_joined_group_gets_the_message_but_no_old_group_ever_does(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("logs").mkdir()
    config = {"api": {"key": "${SECRET}"}, "groups": [{"id": "on", "name": "On", "enabled": True, "tags": ["x"]}]}
    Path("config.json").write_text(json.dumps(config))
    live = [dict(config["groups"][0])]
    monkeypatch.setattr(main, "_recipients", (live, "config.json"))
    old = [_member("on"), _member("never-added"), _member("removed-later")]
    left = {"id": "left", "name": "", "members": [], "blocked": False}
    pending = {"id": "pending", "name": "P", "members": ["uuid-1"], "blocked": False}

    # First look: notes what you're already in, adds nothing.
    assert main.write_group_list(_Lister(old + [left, pending])) == 0
    assert [g["id"] for g in json.loads(Path("config.json").read_text())["groups"]] == ["on"]
    # Left and not-yet-approved groups aren't in the pickers or the Groups list; the count is shown.
    assert [(c["id"], c["members"]) for c in json.loads(policy.CHATS_FILE.read_text())["chats"]] == [
        ("on", 3), ("never-added", 3), ("removed-later", 3)]

    # You join one: on disk and in the running scheduler, with ${VAR}s untouched.
    assert main.write_group_list(_Lister(old + [_member("fresh", "Fresh")])) == 1
    saved = json.loads(Path("config.json").read_text())
    assert saved["api"]["key"] == "${SECRET}" and saved["groups"][0]["tags"] == ["x"]
    assert saved["groups"][1] == {"id": "fresh", "name": "Fresh", "enabled": True}
    assert live[1] == saved["groups"][1]
    assert policy.recipients_for({}, live)[1]["id"] == "fresh"
    assert len(list(Path(".").glob("config.json.*.bak"))) == 1

    # Taken off the list by hand, it stays off.
    saved["groups"].pop()
    Path("config.json").write_text(json.dumps(saved))
    assert main.write_group_list(_Lister(old + [_member("fresh")])) == 0
    assert [g["id"] for g in json.loads(Path("config.json").read_text())["groups"]] == ["on"]

    # An approved request counts as joining, whenever it comes through.
    pending["members"].append("+1555")
    assert main.write_group_list(_Lister(old + [pending])) == 1


def test_a_dry_run_or_unreadable_config_adds_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("logs").mkdir()
    monkeypatch.setattr(main, "_recipients", None)
    assert main.write_group_list(_Lister([_member("a")])) == 0
    assert not main.KNOWN_GROUPS.exists()

    Path("config.json").write_text("{not json")
    monkeypatch.setattr(main, "_recipients", ([], "config.json"))
    main.write_group_list(_Lister([_member("a")]))
    assert main.write_group_list(_Lister([_member("a"), _member("b")])) == 0
    # not marked known, so it's added once the config can be read again
    Path("config.json").write_text('{"groups": []}')
    assert main.write_group_list(_Lister([_member("a"), _member("b")])) == 1


def test_receipts_reach_the_store_and_stop_there(tmp_path, monkeypatch):
    import sqlite3

    import group_activity
    monkeypatch.setattr(group_activity, "init_db", lambda: None)
    import receive_monitor

    monkeypatch.chdir(tmp_path)
    receive_monitor.message_store.add("+1", "dm", "", "out", "hi", mid=1000)
    env = {"sourceNumber": "+1", "sourceUuid": "u", "receiptMessage": {"when": 5000, "isDelivery": True, "timestamps": [1000]}}
    assert receive_monitor.apply_receipt(env)
    env["receiptMessage"] = {"when": 9000, "isRead": True, "timestamps": [1000]}
    assert receive_monitor.apply_receipt(env)
    assert not receive_monitor.apply_receipt({"dataMessage": {"message": "x"}})
    with sqlite3.connect("logs/messages.db") as c:
        assert c.execute("SELECT delivered_at, read_at FROM messages").fetchone() == (5.0, 9.0)


def test_the_group_list_carries_a_fingerprint_of_each_invite_link_never_the_link(tmp_path, monkeypatch):
    import hashlib
    monkeypatch.chdir(tmp_path)
    Path("logs").mkdir()
    monkeypatch.setattr(main, "add_new_groups", lambda groups: 0)
    linked = {**_member("a"), "invite_link": "https://signal.group/#CjQKIabc"}
    odd = {**_member("b"), "invite_link": "https://example.com/#CjQKIabc"}
    main.write_group_list(_Lister([linked, odd, _member("c")]))
    text = policy.CHATS_FILE.read_text()
    assert "CjQKIabc" not in text
    assert [c.get("invite") for c in json.loads(text)["chats"]] == [
        hashlib.sha256(b"CjQKIabc").hexdigest(), None, None]


def test_one_alert_per_run_not_per_group(monkeypatch):
    """ntfy.sh caps alerts per day; a run to many groups sends one, X of Y."""
    alerts = []
    monkeypatch.setattr(main, "_ntfy", lambda *a: alerts.append(a) or True)
    ok = ["sent", "sent", "skipped:threshold", "skipped:paused"]
    main.run_alert(ok)
    assert [(a[1], a[2]) for a in alerts] == [("Sent to 2 of 4 groups.", "default")]
    main.run_alert(["skipped:threshold"] * 3)        # nothing went out: no alert
    assert len(alerts) == 1
    main.run_alert(["sent", "failed:api"])
    assert alerts[-1][1:3] == ("Sent to 1 of 2 groups. 1 failed, details in the console.", "high")


def test_fire_sends_one_alert_for_the_whole_run(monkeypatch):
    alerts = []
    monkeypatch.setattr(main, "run_alert", lambda outcomes: alerts.append(list(outcomes)))
    monkeypatch.setattr(main.policy, "record", lambda *a: None)
    groups = [{"id": i} for i in "abc"]
    outs = iter(["sent", "skipped:threshold", "failed:api"])
    fire = main.make_fire_fn({}, lambda *a, **k: next(outs), groups)
    fire(0, {"message": "hi"})
    assert alerts == [["sent", "skipped:threshold", "failed:api"]]


def test_a_slot_with_several_files_sends_them_all_in_one_message(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.jpg").write_bytes(b"A")
    (tmp_path / "b.mp4").write_bytes(b"B")
    assert policy.media({"image_path": "a.jpg"}) == ["a.jpg"]
    assert policy.media({"image_path": "a.jpg", "image_paths": ["a.jpg", "b.mp4"]}) == ["a.jpg", "b.mp4"]
    assert policy.media({"image_path": None}) == [] and policy.media(None) == []

    posted = []
    client = SignalClient("http://x", "+1000")
    monkeypatch.setattr(client._session, "post", lambda url, json, timeout: posted.append(json) or
                        type("R", (), {"ok": True, "status_code": 201, "json": lambda self: {"timestamp": "7"}})())
    send = main.make_send_fn(client, [{"id": "g1", "enabled": True}])
    assert send("g1", "hi", ["a.jpg", "b.mp4"], bypass_threshold=True) == "sent"
    assert [a.split(";")[1] for a in posted[0]["base64_attachments"]] == ["filename=a.jpg", "filename=b.mp4"]
    with sqlite3.connect("logs/messages.db") as c:
        assert c.execute("SELECT text FROM messages").fetchall() == [("📎 a.jpg, b.mp4\nhi",)]
    assert send("g1", "hi", ["gone.png"], bypass_threshold=True) == "failed:image"


def test_groups_the_account_cannot_post_in_are_skipped_not_failed(monkeypatch):
    alerts, sent = [], []
    monkeypatch.setattr(main, "run_alert", lambda outcomes: alerts.append(list(outcomes)))
    monkeypatch.setattr(main.policy, "record", lambda *a: None)
    monkeypatch.setattr(main, "pace", lambda *a: None)
    client = SignalClient("http://x", "+1000")
    monkeypatch.setattr(client, "list_groups", lambda: [
        {"id": "a", "members": ["+1000"], "admins": [], "permissions": {"send_messages": "every-member"}},
        {"id": "b", "members": ["+1000"], "admins": [], "permissions": {"send_messages": "only-admins"}},
        {"id": "c", "members": ["+2000"], "admins": [], "permissions": {}},
        {"id": "d", "members": ["+1000"], "admins": ["+1000"], "permissions": {"send_messages": "only-admins"}},
    ])
    fire = main.make_fire_fn({}, lambda gid, *a, **k: sent.append(gid) or "sent", [{"id": i} for i in "abcd"], client)
    fire(0, {"message": "hi"})
    assert sent == ["a", "d"]
    assert alerts == [["sent", "skipped:admins-only", "skipped:not-member", "sent"]]

    monkeypatch.setattr(client, "list_groups", lambda: (_ for _ in ()).throw(SignalAPIError("down")))
    sent.clear()
    fire(0, {"message": "hi"})
    assert sent == list("abcd")


def test_a_refused_reply_leaves_a_note_in_the_thread_with_a_safe_reason(tmp_path, monkeypatch):
    import sqlite3
    import requests

    monkeypatch.chdir(tmp_path)
    policy.CONTROL_DIR.mkdir()
    (policy.CONTROL_DIR / "reply-1.json").write_text('{"kind": "reply", "to": "+1555", "text": "hey"}')
    resp = requests.Response()
    resp.status_code, resp._content = 400, b'{"error": "Failed to send message: [413] Rate limit exceeded for +1555"}'
    client = SignalClient("http://x", "+1000")
    monkeypatch.setattr(client._session, "post", lambda *a, **k: resp)
    main.handle_control({}, None, client)
    with sqlite3.connect("logs/messages.db") as c:
        rows = c.execute("SELECT chat, dir, text FROM messages").fetchall()
    assert rows == [("+1555", "note", "Your reply didn't go through (400 rate-limited). Send it again.")]


def test_two_429s_in_a_row_stop_the_run_and_pause_group_sends(tmp_path, monkeypatch):
    import requests

    monkeypatch.chdir(tmp_path)
    alerts = []
    monkeypatch.setattr(main, "_ntfy", lambda *a: alerts.append(a[1]) or True)
    monkeypatch.setattr(main, "run_alert", lambda outcomes: None)
    paces = []
    monkeypatch.setattr(main, "pace", lambda cfg, first, client, slow=1: paces.append(slow))
    monkeypatch.setattr(main, "_paused_until", 0.0)
    limited = requests.Response()
    limited.status_code, limited._content = 429, b'{"error": "rate limit", "challenge_tokens": ["tok-1"]}'
    ok = requests.Response()
    ok.status_code, ok._content = 201, b'{"timestamp": "1"}'
    answers = iter([limited, ok, limited, limited])
    client = SignalClient("http://x", "+1000")
    posts = []
    monkeypatch.setattr(client._session, "post", lambda *a, **k: posts.append(1) or next(answers))
    monkeypatch.setattr(client, "list_groups", lambda: [])
    monkeypatch.setattr(main.message_store, "add", lambda *a, **k: None)
    send = main.make_send_fn(client, [])
    groups = [{"id": i} for i in "abcde"]
    main.make_fire_fn({}, send, groups, client)(0, {"message": "hi"})
    outs = [json.loads(l)["outcome"] for l in policy.HISTORY_FILE.read_text().splitlines()]
    # one refused group doesn't stop the run; two in a row do
    assert outs == ["failed:rate-limited", "sent", "failed:rate-limited", "failed:rate-limited", "skipped:rate-limited"]
    assert len(posts) == 4 and main.sends_paused() and len(alerts) == 1 and "captcha" in alerts[0]
    assert paces == [1, 2, 2, 4]   # each refusal doubles the wait before the next group
    assert json.loads(main.CHALLENGE_FILE.read_text())["challenge_tokens"] == ["tok-1"]

    main.make_fire_fn({}, send, groups, client)(0, {"message": "hi"})   # the next run waits
    assert len(posts) == 4 and len(alerts) == 1


def test_a_refused_reply_never_pauses_group_sends(tmp_path, monkeypatch):
    import requests

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "_paused_until", 0.0)
    policy.CONTROL_DIR.mkdir()
    (policy.CONTROL_DIR / "reply-1.json").write_text('{"kind": "reply", "to": "+1555", "text": "hey"}')
    resp = requests.Response()
    resp.status_code, resp._content = 429, b'{"error": "rate limit"}'
    client = SignalClient("http://x", "+1000")
    monkeypatch.setattr(client._session, "post", lambda *a, **k: resp)
    main.handle_control({}, None, client)
    assert not main.sends_paused()


def test_unpostable_groups_are_listed_with_why_and_left_out_of_the_alert_count(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    alerts = []
    monkeypatch.setattr(main, "_ntfy", lambda title, body, *a: alerts.append(body) or True)
    main.run_alert(["sent", "skipped:threshold", "skipped:admins-only", "skipped:not-member"])
    assert alerts == ["Sent to 1 of 2 groups."]

    client = SignalClient("http://x", "+1000")
    monkeypatch.setattr(client, "list_groups", lambda: [
        {"id": "a", "name": "A", "members": ["+1000"], "admins": [], "permissions": {"send_messages": "every-member"}},
        {"id": "b", "name": "B", "members": ["+1000"], "admins": [], "permissions": {"send_messages": "only-admins"}},
    ])
    monkeypatch.setattr(client, "list_contacts", lambda: [])
    monkeypatch.setattr(main, "add_new_groups", lambda groups: 0)
    main.write_group_list(client)
    assert json.loads(policy.CHATS_FILE.read_text())["post_known"] is True
    chats = json.loads(policy.CHATS_FILE.read_text())["chats"]
    assert [(c["id"], c.get("post")) for c in chats] == [("a", None), ("b", "admins-only")]


def test_a_seen_request_marks_the_chat_opened(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    marked = []
    monkeypatch.setattr(main.message_store, "seen", marked.append)
    (tmp_path / "control").mkdir()
    (tmp_path / "control" / "seen-1.json").write_text('{"kind": "seen", "marks": {"+15550001": 5.0}}')
    (tmp_path / "control" / "seen-2.json").write_text('{"kind": "seen", "marks": "nonsense"}')
    main.handle_control({}, send=None, client=None)
    assert marked == [{"+15550001": 5.0}, {}]


def test_the_listener_says_when_it_connected_and_last_heard(tmp_path, monkeypatch):
    import receive_monitor as rm

    monkeypatch.chdir(tmp_path)
    clock = [1000.0]
    monkeypatch.setattr(rm.time, "time", lambda: clock[0])
    rm.listening(True)
    clock[0] = 1030
    rm.heard()                      # within a minute of the last write: nothing
    assert json.loads(policy.HEALTH_FILE.read_text())["listener"] == {"up": True, "since": 1000.0, "heard": 1000.0}
    clock[0] = 1070
    rm.heard()
    assert json.loads(policy.HEALTH_FILE.read_text())["listener"]["heard"] == 1070
    clock[0] = 1100
    rm.listening(False)
    assert json.loads(policy.HEALTH_FILE.read_text())["listener"] == {"up": False, "since": 1100, "heard": 1070}


def test_fill_sender_ids_names_old_group_messages_by_the_one_member_with_that_name(tmp_path, monkeypatch):
    import sqlite3
    import message_store
    monkeypatch.chdir(tmp_path)
    for mid, who, sid in ((1, "Ola", None), (2, "Kim", None), (3, "Sam", None), (4, "Ola", "keep")):
        message_store.add("g1", "group", "Club", "in", "x", mid=mid, sender=who, sender_id=sid)

    class Fake:
        def list_groups(self):
            return [{"id": "g1", "members": ["u-ola", "u-kim1", "u-kim2", "+1"]}]

        def list_contacts(self, all_recipients=False, timeout=None):
            assert all_recipients
            return [{"uuid": "u-ola", "profile_name": "Ola"}, {"uuid": "u-kim1", "profile_name": "Kim"},
                    {"uuid": "u-kim2", "profile_name": "Kim"}, {"number": "+1", "uuid": "u-sam", "name": "Sam"}]

    main.fill_sender_ids(Fake())
    with sqlite3.connect(message_store.DB_PATH) as c:
        got = dict(c.execute("SELECT mid, sender_id FROM messages").fetchall())
    # Ola: the one member by that name; Kim: two, so none; Sam: as the group lists them; an id it had stays
    assert got == {"1": "u-ola", "2": None, "3": "+1", "4": "keep"}


def test_a_pasted_captcha_lifts_the_challenge_a_429_left(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()
    sent = []

    class Client:
        def submit_captcha(self, token, captcha):
            if captcha == "bad" * 10:
                raise SignalAPIError("refused")
            sent.append((token, captcha))

    good = "signal-hcaptcha.site.challenge.P1_abc-DEF_123"
    assert "isn't asking" in main.solve_captcha(Client(), "signalcaptcha://" + good)
    main.CHALLENGE_FILE.write_text(json.dumps({"at": 1, "challenge_tokens": ["tok-1"]}))
    assert "isn't the captcha link" in main.solve_captcha(Client(), "https://example.com/x y")
    assert "didn't take" in main.solve_captcha(Client(), "bad" * 10)
    assert main.CHALLENGE_FILE.exists()
    assert "took the captcha" in main.solve_captcha(Client(), "signalcaptcha://" + good)
    assert sent == [("tok-1", good)] and not main.CHALLENGE_FILE.exists()
