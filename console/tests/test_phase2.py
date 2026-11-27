"""Per-contact features: variants, the runner capability gate, requests."""
import json
import os

import pytest
from fastapi.testclient import TestClient

from console import adapters, app as app_mod, apply as apply_mod, hosts, message, paths, runner, validate
from tests.test_apply import FakeHost

ALL = set(["targets", "variants", "one_off", "paused_until", "bypass_threshold",
           "pacing", "blackout_dates", "control", "history", "chats", "conversations", "chat_files"])


def test_variants_parse_render_stamp_round_trip():
    variants = [{"name": "weekend", "text": "Sat text", "image_paths": ["IMG's/w.png", "IMG's/v.mp4"]},
                {"name": "late", "text": "Night", "image_paths": []}]
    raw = message.render("Default", [], variants)
    assert message.parse(raw) == ("Default", [])          # shared regex unaffected
    assert message.parse_variants(raw) == variants
    assert message.stray_headings(raw) == []                 # variant headings aren't strays
    cfg = {"schedule": [{"time": "1"}, {"time": "2", "variant": "weekend"}, {"time": "3", "variant": "gone"}]}
    out = message.stamp(cfg, "Default", [], variants)["schedule"]
    assert [(s["message"], s["image_path"], s.get("image_paths")) for s in out] == [
        ("Default", None, None), ("Sat text", "IMG's/w.png", ["IMG's/w.png", "IMG's/v.mp4"]), ("Default", None, None)]


def _model(signal_config):
    m = adapters.normalize("signal", signal_config)
    m["message"] = {"text": "body", "image_paths": [], "variants": []}
    return m


def test_gate_refuses_phase2_keys_for_an_old_runner(signal_config):
    m = _model(signal_config)
    assert validate.validate("signal", m, lambda p: True) == []      # plain model: fine
    m["slots"][0]["targets"] = {"tags": ["core"], "ids": []}
    assert "runner" in validate.validate("signal", m, lambda p: True)
    assert validate.validate("signal", m, lambda p: True, ALL) == []


def test_phase2_field_errors(signal_config):
    m = _model(signal_config)
    m["message"]["variants"] = [{"name": "a:b", "text": "## nope", "image_paths": []}]
    m["slots"][0]["variant"] = "missing"
    m["slots"][1].update(mode="once", date="2026-13-40")
    m["recipients"][0]["paused_until"] = "soon"
    m["pacing"] = {"min_seconds": 9, "max_seconds": 3}
    m["blackout_dates"] = ["xmas"]
    errs = validate.validate("signal", m, lambda p: True, ALL)
    for field in ["variants[0].name", "variants[0].text", "slots[0].variant", "slots[1].date",
                  "recipients[0].paused_until", "pacing", "blackout_dates"]:
        assert field in errs
    assert not any("nope" in e or "soon" in e for e in errs)   # never echo values


def _hosts(signal_config, features=ALL):
    local = FakeHost("local", "/srv/app", running=True)
    repo = "/srv/app/signal"
    local.files[f"{repo}/config.json"] = json.dumps(signal_config).encode()
    local.files[f"{repo}/MESSAGE.md"] = b"## Message\nbody\n\n## Image\n\n"
    if features is not None:
        local.files[f"{repo}/logs/runner.json"] = json.dumps({"version": 2, "features": sorted(features)}).encode()
    return local, repo


def test_apply_writes_variants_and_targeted_slots(signal_config):
    local, repo = _hosts(signal_config)
    state = apply_mod.read_state(local, "signal")
    assert state["runner"]["version"] == 2
    state["message"]["variants"] = [{"name": "weekend", "text": "Sat text", "image_paths": []}]
    state["slots"][1]["variant"] = "weekend"
    state["slots"][1]["targets"] = {"tags": ["core"], "ids": []}
    res = apply_mod.apply(local, "signal", state)
    assert res["errors"] == []
    cfg = json.loads(local.files[f"{repo}/config.json"])
    assert cfg["schedule"][1]["message"] == "Sat text" and cfg["schedule"][0]["message"] == "body"
    assert cfg["schedule"][1]["targets"] == {"tags": ["core"], "ids": []}
    assert b"## Message: weekend\nSat text" in local.files[f"{repo}/MESSAGE.md"]


def test_apply_refuses_targets_when_runner_is_old(signal_config):
    local, repo = _hosts(signal_config, features=None)
    state = apply_mod.read_state(local, "signal")
    state["slots"][0]["targets"] = {"tags": ["core"], "ids": []}
    before = local.files[f"{repo}/config.json"]
    res = apply_mod.apply(local, "signal", state)
    assert res["errors"] == ["runner"] and local.files[f"{repo}/config.json"] == before


@pytest.fixture
def client(signal_config, monkeypatch):
    local, repo = _hosts(signal_config)
    hs = {"local": local}
    monkeypatch.setattr(app_mod, "_host", lambda n: hs[n])
    return TestClient(app_mod.app), local, repo


def test_request_writes_one_control_file(client):
    c, local, repo = client
    res = c.post("/api/request", json={"platform": "signal", "host": "local", "kind": "now", "slot": 0})
    assert res.status_code == 200
    written = [k for k in local.files if k.startswith(f"{repo}/control/now-")]
    assert len(written) == 1 and json.loads(local.files[written[0]]) == {"kind": "now", "slot": 0}
    assert any("mkdir -p" in cmd for cmd in local.commands)


def test_request_errors_never_echo_text(client):
    c, local, repo = client
    r = c.post("/api/request", json={"platform": "signal", "host": "local", "kind": "reply",
                                     "to": "", "text": "secret words"})
    assert r.status_code == 400 and "secret words" not in r.text
    assert c.post("/api/request", json={"platform": "signal", "host": "local", "kind": "test"}).status_code == 400
    del local.files[f"{repo}/logs/runner.json"]
    assert c.post("/api/request", json={"platform": "signal", "host": "local", "kind": "now",
                                        "slot": 0}).status_code == 409


def test_history_reads_jsonl_tail(tmp_path, monkeypatch):
    repo = tmp_path / "local" / "signal" / "logs"
    repo.mkdir(parents=True)
    (repo / "sends.jsonl").write_text(
        '{"at": "2026-10-14T09:00:00", "slot": 0, "id": "g", "name": "G", "outcome": "sent"}\nnot json\n')
    monkeypatch.setattr(paths, "HOME", {"local": str(tmp_path / "local")})
    rows = runner.history(hosts.LocalHost("local"), "signal")
    assert rows == [{"at": "2026-10-14T09:00:00", "slot": 0, "id": "g", "name": "G", "outcome": "sent"}]


def test_chat_requests_are_checked_per_platform_and_runner(signal_config):
    local, repo = _hosts(signal_config)
    ok = lambda platform, req, f=ALL: runner.request(local, platform, req, sorted(f))
    name = ok("signal", {"kind": "expire", "to": "+1", "seconds": 3600})
    assert json.loads(local.files[f"{repo}/control/{name}"]) == {"kind": "expire", "to": "+1", "seconds": 3600}
    for platform, req in [("signal", {"kind": "secret", "to": "5"}),           # Telegram only
                          ("telegram", {"kind": "expire", "to": "5", "seconds": 60}),  # Signal only
                          ("signal", {"kind": "expire", "to": "+1", "seconds": -1}),
                          ("signal", {"kind": "expire", "to": "+1", "seconds": True}),
                          ("telegram", {"kind": "reply", "to": "5", "text": "x", "type": "group"})]:
        with pytest.raises(ValueError):
            ok(platform, req)
    old = ALL - {"conversations"}
    ok("telegram", {"kind": "reply", "to": "5", "text": "x"}, old)            # plain DM: fine on v2
    for platform, req in [("signal", {"kind": "reply", "to": "+1", "text": "x"}),
                          ("telegram", {"kind": "reply", "to": "5", "text": "x", "type": "secret"}),
                          ("telegram", {"kind": "secret", "to": "5"})]:
        with pytest.raises(runner.NotSupported):
            ok(platform, req, old)


def test_a_join_request_only_carries_a_real_signal_invite(signal_config):
    local, repo = _hosts(signal_config)
    new = sorted(ALL | {"group_join"})
    link = "https://signal.group/#CjQKIabc"
    name = runner.request(local, "signal", {"kind": "join", "to": "group.x", "url": link}, new)
    assert json.loads(local.files[f"{repo}/control/{name}"]) == {"kind": "join", "to": "group.x", "url": link}
    runner.request(local, "signal", {"kind": "join", "to": "group.x", "url": "sgnl://signal.group/#abc"}, new)
    for platform, req in [("telegram", {"to": "5", "url": link}),
                          ("signal", {"url": link}),
                          ("signal", {"to": "group.x"}),
                          ("signal", {"to": "group.x", "url": "http://signal.group/#abc"}),
                          ("signal", {"to": "group.x", "url": "https://signal.group/"}),
                          ("signal", {"to": "group.x", "url": "https://signal.group/#abc\n"}),
                          ("signal", {"to": "group.x", "url": "https://signal.group.evil.example/#abc"}),
                          ("signal", {"to": "group.x", "url": "https://signal.group@evil.example/#abc"})]:
        with pytest.raises(ValueError):
            runner.request(local, platform, {"kind": "join", **req}, new)
    with pytest.raises(runner.NotSupported):
        runner.request(local, "signal", {"kind": "join", "to": "group.x", "url": link}, sorted(ALL))


def test_conversations_and_senders_read_the_repo_databases(tmp_path, monkeypatch):
    import sqlite3
    import time

    logs = tmp_path / "local" / "signal" / "logs"
    logs.mkdir(parents=True)
    with sqlite3.connect(logs / "messages.db") as c:
        c.execute("CREATE TABLE messages (ts REAL, chat TEXT, type TEXT, name TEXT, dir TEXT, text TEXT, mid TEXT)")
        c.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?,NULL)", [
            (time.time() - 2 * runner.KEEP_SECONDS, "+1", "dm", "Old", "in", "stale"),
            (time.time() - 60, "+1", "dm", "Pat", "in", "hello"),
        ])
    with sqlite3.connect(logs / "group_activity.db") as c:
        c.execute("CREATE TABLE dm_senders (number TEXT, name TEXT, last_seen TEXT)")
        c.executemany("INSERT INTO dm_senders VALUES (?,?,?)",
                      [("+1", "Pat", "2026-08-01 10:00"), ("+2", "Sam", "2026-08-03 09:00")])
    monkeypatch.setattr(paths, "HOME", {"local": str(tmp_path / "local")})
    h = hosts.LocalHost("local")
    rows = runner.conversations(h, "signal")
    assert [(r["chat"], r["dir"], r["text"]) for r in rows] == [("+1", "in", "hello")]
    assert [s["number"] for s in runner.senders(h, "signal")] == ["+2", "+1"]
    assert runner.conversations(h, "telegram") == []   # no repo / no db: empty, not an error


def test_chat_files_are_staged_and_checked(signal_config):
    local, repo = _hosts(signal_config)
    ref = runner.chat_file(local, "telegram", "C:\\Users\\x\\IMG 1.jpg", b"jpeg", sorted(ALL))
    token, name = ref.split("/")
    assert len(token) == 32 and name == "IMG 1.jpg"
    assert local.files[f"{paths.repo_path('telegram', 'local')}/control/files/{ref}"] == b"jpeg"
    for fname, data in [("", b"x"), ("..", b"x"), ("a.txt", b""), ("big.bin", b"x" * (runner.FILE_MAX + 1))]:
        with pytest.raises(ValueError):
            runner.chat_file(local, "telegram", fname, data, sorted(ALL))
    with pytest.raises(runner.NotSupported):
        runner.chat_file(local, "telegram", "a.jpg", b"x", sorted(ALL - {"chat_files"}))

    ok = lambda req, f=ALL: runner.request(local, "telegram", req, sorted(f))
    queued = ok({"kind": "reply", "to": "5", "file": ref})                    # a file needs no text
    assert json.loads(local.files[f"{paths.repo_path('telegram', 'local')}/control/{queued}"])["file"] == ref
    pdf = "b" * 32 + "/a.pdf"
    ok({"kind": "reply", "to": "5", "text": "x", "file": pdf})
    for req in [{"kind": "reply", "to": "5", "file": "../etc/passwd"},
                {"kind": "reply", "to": "5", "file": pdf, "type": "secret"},   # secret chats: photos only
                {"kind": "secret", "to": "5", "file": ref}]:
        with pytest.raises(ValueError):
            ok(req)
    with pytest.raises(runner.NotSupported):
        ok({"kind": "reply", "to": "5", "file": ref}, ALL - {"chat_files"})

    # chat_albums: up to 10 photos and videos in one reply
    album = ALL | {"chat_albums"}
    jpg, mp4 = "c" * 32 + "/1.jpg", "d" * 32 + "/2.MP4"
    queued = ok({"kind": "reply", "to": "5", "text": "x", "files": [jpg, mp4]}, album)
    assert json.loads(local.files[f"{paths.repo_path('telegram', 'local')}/control/{queued}"])["files"] == [jpg, mp4]
    ok({"kind": "reply", "to": "5", "files": [pdf]}, album)                    # one of anything
    for req in [{"kind": "reply", "to": "5", "files": [jpg, pdf]},              # an album takes no other files
                {"kind": "reply", "to": "5", "files": [jpg] * 11},
                {"kind": "reply", "to": "5", "files": []},
                {"kind": "reply", "to": "5", "files": [jpg, "../x"]},
                {"kind": "reply", "to": "5", "files": [jpg], "file": jpg},
                {"kind": "reply", "to": "5", "files": [jpg, mp4], "type": "secret"}]:   # secret: photos only
        with pytest.raises(ValueError):
            ok(req, album)
    with pytest.raises(runner.NotSupported):
        ok({"kind": "reply", "to": "5", "files": [jpg, mp4]})


def test_message_actions_need_a_message_id_and_the_new_runner(signal_config):
    local, repo = _hosts(signal_config)
    new = ALL | {"chat_actions"}
    ok = lambda platform, req, f=new: runner.request(local, platform, req, sorted(f))
    name = ok("signal", {"kind": "react", "to": "+1", "mid": "1730000000000", "emoji": "👍"})
    assert json.loads(local.files[f"{repo}/control/{name}"]) == {
        "kind": "react", "to": "+1", "mid": "1730000000000", "emoji": "👍"}
    ok("telegram", {"kind": "react", "to": "5", "mid": 12, "emoji": ""})       # "" takes it back
    ok("telegram", {"kind": "edit", "to": "5", "mid": 12, "text": "fixed"})
    ok("signal", {"kind": "delete", "to": "+1", "mid": "99"})
    ok("telegram", {"kind": "reply", "to": "5", "text": "yes", "quote": "12"})
    for platform, req in [("signal", {"kind": "delete", "to": "+1"}),                  # no mid
                          ("signal", {"kind": "delete", "to": "+1", "mid": "1; rm"}),
                          ("telegram", {"kind": "edit", "to": "5", "mid": 1, "text": " "}),
                          ("telegram", {"kind": "react", "to": "5", "mid": 1, "emoji": "x" * 17}),
                          ("telegram", {"kind": "reply", "to": "5", "text": "x", "quote": "abc"}),
                          ("telegram", {"kind": "reply", "to": "5", "text": "x", "quote": "1", "type": "secret"}),
                          ("telegram", {"kind": "react", "mid": 1, "emoji": "👍"})]:   # no chat
        with pytest.raises(ValueError):
            ok(platform, req)
    for req in [{"kind": "react", "to": "5", "mid": 1, "emoji": "👍"},
                {"kind": "reply", "to": "5", "text": "x", "quote": "1"}]:
        with pytest.raises(runner.NotSupported):
            ok("telegram", req, ALL)


def test_group_rows_carry_their_sender_and_channels_are_marked(tmp_path, monkeypatch):
    import sqlite3
    import time

    logs = tmp_path / "local" / "telegram" / "logs"
    logs.mkdir(parents=True)
    with sqlite3.connect(logs / "messages.db") as c:
        c.execute("CREATE TABLE messages (ts REAL, chat TEXT, type TEXT, name TEXT, dir TEXT, text TEXT, mid TEXT,"
                  " sender TEXT, sender_id TEXT)")
        c.execute("INSERT INTO messages VALUES (?, '-100', 'group', 'Club', 'in', 'hi', '1', 'Ola', '42')", (time.time(),))
    (logs / "chats.json").write_text(json.dumps({"chats": [
        {"id": -100, "name": "Club", "type": "group"},
        {"id": -200, "name": "News", "type": "group", "broadcast": True}]}))
    monkeypatch.setattr(paths, "HOME", {"local": str(tmp_path / "local")})
    h = hosts.LocalHost("local")
    assert [(r["type"], r["sender"]) for r in runner.conversations(h, "telegram")] == [("group", "Ola")]
    # the id lets the page open a direct chat with them
    assert [r["sender_id"] for r in runner.conversations(h, "telegram", chat="-100")] == ["42"]
    assert [c["broadcast"] for c in runner.chats(h, "telegram")["chats"]] == [False, True]


def test_an_unchanged_conversations_poll_comes_back_as_same(tmp_path, monkeypatch):
    import sqlite3
    import time

    repo = tmp_path / "local" / "signal"
    (repo / "logs").mkdir(parents=True)
    (repo / "logs" / "runner.json").write_text(json.dumps({"features": ["conversations"]}))
    db = repo / "logs" / "messages.db"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE messages (ts REAL, chat TEXT, type TEXT, name TEXT, dir TEXT, text TEXT, mid TEXT)")
        c.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,NULL)", (time.time() - 60, "+1", "dm", "Pat", "in", "hi"))
    monkeypatch.setattr(paths, "HOME", {"local": str(tmp_path / "local")})
    client = TestClient(app_mod.app)
    monkeypatch.setattr(app_mod.auth, "valid", lambda token: True)
    first = client.get("/api/conversations?platform=signal&host=local").json()
    assert [m["text"] for m in first["messages"]] == ["hi"] and first["tag"]
    assert client.get(f"/api/conversations?platform=signal&host=local&tag={first['tag']}").json() == {"same": True}
    with sqlite3.connect(db) as c:
        c.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,NULL)", (time.time(), "+1", "dm", "Pat", "in", "again"))
    os.utime(db, ns=(time.time_ns(), time.time_ns() + 10**9))   # a filesystem with coarse mtimes still moves on
    again = client.get(f"/api/conversations?platform=signal&host=local&tag={first['tag']}").json()
    assert [m["text"] for m in again["messages"]] == ["hi", "again"] and again["tag"] != first["tag"]


def test_keep_hours_round_trips_and_needs_the_updated_automation(signal_config):
    m = _model(signal_config)
    assert m["keep_hours"] == 24
    assert "keep_hours" not in adapters.denormalize("signal", m, signal_config)   # default: no key written
    m["keep_hours"] = 72
    raw = adapters.denormalize("signal", m, signal_config)
    assert raw["keep_hours"] == 72 and adapters.normalize("signal", raw)["keep_hours"] == 72
    m["keep_hours"] = 24
    assert "keep_hours" not in adapters.denormalize("signal", m, raw)              # back to a day: key gone
    assert adapters.normalize("signal", {**raw, "keep_hours": "72"})["keep_hours"] == 24   # junk reads as a day
    m["keep_hours"] = 72
    assert "runner" in validate.validate("signal", m, lambda p: True, ALL)
    assert validate.validate("signal", m, lambda p: True, ALL | {"keep_hours"}) == []
    for bad in (0, 169, 1.5, True, "24"):
        m["keep_hours"] = bad
        assert "keep_hours" in validate.validate("signal", m, lambda p: True, ALL | {"keep_hours"})


def test_the_list_gets_slim_group_rows_and_an_open_group_gets_them_in_full(tmp_path, monkeypatch):
    import sqlite3
    import time

    logs = tmp_path / "local" / "signal" / "logs"
    logs.mkdir(parents=True)
    now = time.time()
    with sqlite3.connect(logs / "messages.db") as c:
        c.execute("CREATE TABLE messages (ts REAL, chat TEXT, type TEXT, name TEXT, dir TEXT, text TEXT, mid TEXT)")
        c.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?,NULL)", [
            (now - 50, "g1", "group", "G", "in", "one"), (now - 40, "+1", "dm", "Pat", "in", "dm1"),
            (now - 30, "g1", "group", "G", "in", "two"), (now - 20, "g2", "group", "H", "in", "solo"),
            (now - 10, "+1", "dm", "Pat", "out", "dm2"),
        ])
    monkeypatch.setattr(paths, "HOME", {"local": str(tmp_path / "local")})
    h = hosts.LocalHost("local")
    rows = runner.conversations(h, "signal")
    assert [(r["chat"], r.get("text")) for r in rows] == [
        ("g1", None), ("+1", "dm1"), ("g1", "two"), ("g2", "solo"), ("+1", "dm2")]
    assert "text" not in rows[0] and rows[0]["dir"] == "in"
    assert [r["text"] for r in runner.conversations(h, "signal", chat="g1")] == ["one", "two"]
    assert [r["text"] for r in runner.conversations(h, "signal", chat="g1", limit=1)] == ["two"]
    assert runner.conversations(h, "signal", chat="x' ; rm -rf /tmp/nope '") == []


def test_the_group_list_says_why_a_group_cant_be_posted_in(tmp_path, monkeypatch):
    logs = tmp_path / "local" / "signal" / "logs"
    logs.mkdir(parents=True)
    (logs / "chats.json").write_text(json.dumps({"updated_at": "x", "chats": [
        {"id": "g1", "name": "A", "type": "group", "post": "admins-only"}, {"id": "g2", "name": "B", "type": "group"}]}))
    monkeypatch.setattr(paths, "HOME", {"local": str(tmp_path / "local")})
    listed = runner.chats(hosts.LocalHost("local"), "signal")
    assert [c["post"] for c in listed["chats"]] == ["admins-only", ""]
    assert listed["post_known"] is False   # an older automation's list: no "can send" claims
    (logs / "chats.json").write_text(json.dumps({"updated_at": "x", "post_known": True, "chats": []}))
    assert runner.chats(hosts.LocalHost("local"), "signal")["post_known"] is True


def test_health_passes_on_only_the_counts(tmp_path, monkeypatch):
    from datetime import date

    logs = tmp_path / "local" / "telegram" / "logs"
    logs.mkdir(parents=True)
    (logs / "health.json").write_text(json.dumps(
        {"alerts": {date.today().isoformat(): 41, "2000-01-01": 3}, "secret_chats": 33, "other": "x",
         "unread_check": {"at": 1700000000.5, "found": 2, "extra": "x"}}))
    monkeypatch.setattr(paths, "HOME", {"local": str(tmp_path / "local")})
    h = hosts.LocalHost("local")
    assert runner.health(h, "telegram") == {"alerts_today": 41, "secret_chats": 33, "listener": None,
                                            "unread_check": {"at": 1700000000.5, "found": 2, "failed": False}}
    assert runner.health(h, "signal") == {"alerts_today": None, "secret_chats": None, "unread_check": None, "listener": None}
    slogs = tmp_path / "local" / "signal" / "logs"
    slogs.mkdir(parents=True)
    (slogs / "health.json").write_text(json.dumps({"listener": {"up": True, "since": 5, "heard": "x", "who": "y"}}))
    assert runner.health(h, "signal")["listener"] == {"up": True, "since": 5, "heard": None}


def test_seen_and_unread_requests_are_checked(tmp_path):
    h = hosts.LocalHost("local")
    feats = ["control", "conversations", "unread_keep"]
    with pytest.raises(ValueError):
        runner.request(h, "signal", {"kind": "seen", "marks": {}}, feats)
    with pytest.raises(ValueError):
        runner.request(h, "signal", {"kind": "seen", "marks": {"+1": "soon"}}, feats)
    with pytest.raises(ValueError):
        runner.request(h, "signal", {"kind": "seen", "marks": {str(i): 1 for i in range(runner.SEEN_MAX + 1)}}, feats)
    with pytest.raises(runner.NotSupported):
        runner.request(h, "signal", {"kind": "seen", "marks": {"+1": 5}}, ["control"])
    with pytest.raises(runner.NotSupported):
        runner.request(h, "signal", {"kind": "unread"}, feats + ["unread_check"])   # Telegram only
    with pytest.raises(runner.NotSupported):
        runner.request(h, "telegram", {"kind": "unread"}, feats)


def test_unopened_direct_messages_are_listed_past_the_window(tmp_path, monkeypatch):
    import sqlite3
    import time

    repo = tmp_path / "local" / "signal"
    (repo / "logs").mkdir(parents=True)
    with sqlite3.connect(repo / "logs" / "messages.db") as c:
        c.execute("CREATE TABLE messages (ts REAL, chat TEXT, type TEXT, name TEXT, dir TEXT, text TEXT, mid TEXT,"
                  " seen_at REAL)")
        old = time.time() - 3 * 86400
        c.executemany("INSERT INTO messages VALUES (?, ?, ?, '', ?, 'x', NULL, ?)", [
            (old, "+1", "dm", "in", None), (old, "+1", "dm", "in", 5.0), (old, "+1", "dm", "out", None),
            (old, "g", "group", "in", None), (time.time(), "+2", "dm", "out", 5.0)])
    monkeypatch.setattr(paths, "HOME", {"local": str(tmp_path / "local")})
    rows = runner.conversations(hosts.LocalHost("local"), "signal", 86400)
    assert [(r["chat"], r["dir"]) for r in rows] == [("+1", "in"), ("+2", "out")]


def test_group_search_finds_every_word_in_any_case_newest_first(tmp_path, monkeypatch):
    import sqlite3
    import time

    logs = tmp_path / "local" / "telegram" / "logs"
    logs.mkdir(parents=True)
    now = time.time()
    with sqlite3.connect(logs / "messages.db") as c:
        c.execute("CREATE TABLE messages (ts REAL, chat TEXT, type TEXT, name TEXT, dir TEXT, text TEXT, mid TEXT,"
                  " sender TEXT)")
        c.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?)", [
            (now - 2 * runner.KEEP_SECONDS, "-1", "group", "Club", "in", "Bike for sale", "1", "Old"),   # past the window
            (now - 300, "-1", "group", "Club", "in", "SALE: my BIKE, cheap", "2", "Ola"),
            (now - 200, "-1", "group", "Club", "in", "bike only, no sale", "3", "Ola"),
            (now - 100, "-2", "group", "Runners", "in", "Велосипед for sale, bike in town", "7", "Kim"),
            (now - 90, "-1", "group", "Club", "in", None, "4", "Ola"),                  # a photo, no text
            (now - 80, "-1", "group", "Club", "in", "unrelated", "5", "Ola"),
            (now - 70, "+5", "dm", "Pat", "in", "my bike sale", "6", None),             # direct: not searched
        ])
    monkeypatch.setattr(paths, "HOME", {"local": str(tmp_path / "local")})
    h = hosts.LocalHost("local")
    hits = runner.search(h, "telegram", "  Sale   bike ")
    assert [(r["chat"], r["mid"], r["sender"]) for r in hits] == [("-2", "7", "Kim"), ("-1", "3", "Ola"), ("-1", "2", "Ola")]
    # how far back each one is in its group, so the page loads enough of the thread to show it
    assert [r["back"] for r in hits] == [1, 3, 4]
    assert runner.search(h, "telegram", "велосипед")[0]["mid"] == "7"   # not just ASCII
    assert runner.search(h, "telegram", "") == []
    assert runner.search(h, "signal", "bike") == []                    # no database there: empty
    long = "x " * 200 + "needle" + " y" * 200
    with sqlite3.connect(logs / "messages.db") as c:
        c.execute("INSERT INTO messages VALUES (?, '-1', 'group', 'Club', 'in', ?, '8', 'Ola')", (now, long))
    snip = runner.search(h, "telegram", "needle")[0]["text"]
    assert "needle" in snip and len(snip) < 200 and snip.startswith("…") and snip.endswith("…")


def test_search_endpoint_needs_groups_and_sends_the_words_on_stdin(tmp_path, monkeypatch):
    import json as _json
    from fastapi.testclient import TestClient
    from console import app as app_mod

    repo = tmp_path / "local" / "signal"
    (repo / "logs").mkdir(parents=True)
    (repo / "config.json").write_text("{}")
    monkeypatch.setattr(paths, "HOME", {"local": str(tmp_path / "local")})
    seen = []
    monkeypatch.setattr(hosts.LocalHost, "run", lambda self, cmd, stdin=None: seen.append((cmd, stdin)) or (0, "[]"))
    client = TestClient(app_mod.app)
    (repo / "logs" / "runner.json").write_text(_json.dumps({"features": ["conversations"]}))
    assert client.post("/api/search", json={"platform": "signal", "host": "local", "q": "bike"}).json() == {"available": False, "hits": []}
    (repo / "logs" / "runner.json").write_text(_json.dumps({"features": ["conversations", "group_chats"]}))
    assert client.post("/api/search", json={"platform": "signal", "host": "local", "q": "secret word"}).json() == {"available": True, "hits": []}
    cmd, stdin = seen[-1]
    assert "secret" not in cmd and b"secret word" in stdin
    assert client.post("/api/search", json={"platform": "signal", "host": "local", "q": "x" * 201}).status_code == 400
