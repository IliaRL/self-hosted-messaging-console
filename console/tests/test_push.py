"""console/push.py: devices, sending, and spotting new incoming direct messages (synthetic)."""
import asyncio
import json
import os
import sqlite3
import types

import pytest

from console import push

SUB = {"endpoint": "https://web.push.apple.com/abc", "keys": {"p256dh": "k", "auth": "a"}}


@pytest.fixture(autouse=True)
def _tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(push, "PATH", str(tmp_path / "push.json"))


def test_devices_are_kept_owner_only_and_checked():
    assert len(push.public_key()) > 80   # an uncompressed P-256 point, base64url
    assert oct(os.stat(push.PATH).st_mode & 0o777) == "0o600"
    with pytest.raises(ValueError):
        push.add({"endpoint": "http://plain.example/x", "keys": SUB["keys"]})
    with pytest.raises(ValueError):
        push.add({"endpoint": SUB["endpoint"]})
    assert push.add(SUB) == 1
    assert push.add(SUB) == 1   # the same device again
    push.remove(SUB["endpoint"])
    assert push.devices() == []


def test_send_reaches_each_device_and_forgets_ended_ones(monkeypatch):
    push.add(SUB)
    push.add({**SUB, "endpoint": "https://web.push.apple.com/gone"})
    sent = []

    def webpush(sub, data, **kw):
        sent.append((sub["endpoint"], json.loads(data), kw["ttl"], kw["headers"]))
        if sub["endpoint"].endswith("gone"):
            raise push.WebPushException("gone", response=types.SimpleNamespace(status_code=410))

    monkeypatch.setattr(push, "webpush", webpush)
    assert push.send("Xbox", "You got a message on Xbox", "/#unread") == 1
    assert sent[0][1] == {"title": "Xbox", "body": "You got a message on Xbox", "url": "/#unread"}
    assert sent[0][2] == push.TTL and sent[0][3] == {"Urgency": "high"}
    assert [d["endpoint"] for d in push.devices()] == [SUB["endpoint"]]


def test_only_new_incoming_direct_messages_count(tmp_path):
    db = tmp_path / "messages.db"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE messages (ts REAL, chat TEXT, type TEXT, dir TEXT, text TEXT)")
        c.execute("INSERT INTO messages VALUES (1, 'a', 'dm', 'in', 'x')")
    top, _ = push._newest_in(str(db), 0)
    with sqlite3.connect(db) as c:
        c.executemany("INSERT INTO messages VALUES (2, ?, ?, ?, 'x')",
                      [("a", "dm", "out"), ("g", "group", "in"), ("b", "secret", "in"), ("a", "dm", "in")])
    assert push._newest_in(str(db), top) == (top + 4, 2)
    assert push._newest_in(str(tmp_path / "missing.db"), 7) == (7, 0)


def test_watch_pushes_once_per_app_with_new_messages(tmp_path, monkeypatch):
    from console import hosts, paths

    monkeypatch.setattr(paths, "HOME", {"local": str(tmp_path / "local")})
    for p in paths.PLATFORMS:
        logs = tmp_path / "local" / paths.REPO_DIR[p] / "logs"
        logs.mkdir(parents=True)
        with sqlite3.connect(logs / "messages.db") as c:
            c.execute("CREATE TABLE messages (ts REAL, chat TEXT, type TEXT, dir TEXT, text TEXT)")
    monkeypatch.setattr(hosts, "get_host", lambda h: hosts.LocalHost(h) if h == "local" else object())
    monkeypatch.setattr(push, "TICK", 0.01)
    push.add(SUB)
    pushed = []
    monkeypatch.setattr(push, "send", lambda title, body, url: pushed.append(title))

    async def run():
        task = asyncio.create_task(push.watch())
        await asyncio.sleep(0.05)
        db = tmp_path / "local" / paths.REPO_DIR["telegram"] / "logs" / "messages.db"
        with sqlite3.connect(db) as c:
            c.executemany("INSERT INTO messages VALUES (1, 'a', 'dm', 'in', 'x')", [(), ()])
        await asyncio.sleep(0.1)
        task.cancel()

    asyncio.run(run())
    assert pushed == ["Xbox"]


@pytest.mark.parametrize("endpoint", [
    "https://evil.example/push", "https://web.push.apple.com.evil.example/x", "https://127.0.0.1/x",
    "https://user@web.push.apple.com/x", "https://web.push.apple.com:8443/x", "http://web.push.apple.com/x",
])
def test_only_the_browsers_push_services_are_accepted(endpoint):
    with pytest.raises(ValueError):
        push.add({"endpoint": endpoint, "keys": SUB["keys"]})


def test_known_push_services_are_accepted():
    for e in ("https://fcm.googleapis.com/fcm/send/x", "https://updates.push.services.mozilla.com/wpush/v2/x",
              "https://wns2-par02p.notify.windows.com/w/?token=x"):
        push.add({"endpoint": e, "keys": SUB["keys"]})
    assert len(push.devices()) == 3
